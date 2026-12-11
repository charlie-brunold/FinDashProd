import json
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from flask import Blueprint, Response, abort, g, jsonify, redirect, render_template, request, url_for
from openai import APITimeoutError, OpenAIError
from openpyxl.utils.exceptions import InvalidFileException

from app.deals import storage
from app.deals.addbacks.review import CATEGORY_NAMES, addback_summary
from app.deals.audit.events import list_entries, log
from app.deals.health_check.rules import fmt_money
from app.deals.insights import MAX_QUESTION_LENGTH, ask_insights, collect_evidence, validate_answer
from app.deals.model_client import groq_enabled
from app.deals.outputs.documents import (
    generate_memo,
    generate_questions,
    key_metrics,
    memo_markdown,
    memo_pdf,
)
from app.deals.pitch_vs_reality.claims import METRIC_NAMES, compare_claims
from app.deals.standardization.mapping import (
    APPROVAL_THRESHOLD,
    MAPPED_STATEMENTS,
    deal_periods,
    is_active,
    map_sheet,
    template,
    values_table,
)
from app.deals.upload.parsers import STATEMENT_NAMES, STATEMENT_TYPES
from app.deals.workflow import process_deal, recompute
from app.openai_client import FRONTIER_MODEL, configured_api_key
from app.paths import REPO_ROOT

bp = Blueprint("deals", __name__, url_prefix="/deals", template_folder="templates")

DEMO_DIR = REPO_ROOT / "demo"
DEFAULT_DEMO = "bean-and-barrel"
DEMO_PRESETS = {
    DEFAULT_DEMO: {
        "company": "Bean & Barrel Coffee Co.",
        "description": "A fictional coffee chain with three years of financials and six issues to review.",
        "button": "Load demo deal",
        "files": ("bean_and_barrel_financials.xlsx", "bean_and_barrel_cim.pdf"),
    },
    "cairnwell": {
        "company": "Cairnwell Microdevices",
        "description": "A fictional chip manufacturer with four years of financials, a management report, and a seller pitch.",
        "button": "Load Cairnwell demo",
        "files": ("cairnwell_financials.xlsx", "cairnwell_seller_cim.pdf"),
        "built_in_rules": True,
    },
}
TABS = (
    ("upload", "Upload"),
    ("standardized", "Standardized"),
    ("health", "Health Check"),
    ("addbacks", "Add-backs"),
    ("pitch", "Pitch vs Reality"),
    ("insights", "Deal Insights"),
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
        g.deal_db = storage.connect()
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


def create_deal(company, workbook, pdf=None, *, preset=None):
    connection = db()
    deal_id = storage.create_deal(connection, company)
    try:
        if preset is not None:
            log(connection, deal_id, "user", "demo deal loaded", {
                "preset": preset, "built_in_rules": DEMO_PRESETS[preset].get("built_in_rules", False),
            })
        process_deal(connection, deal_id, workbook, pdf)
    except Exception:
        connection.rollback()
        raise
    return deal_id


# ---- pages ----

def render_list(error=None, status=200):
    deals = db().execute(
        "SELECT d.*, (SELECT COUNT(*) FROM flags f WHERE f.deal_id = d.id AND f.status = 'open') AS open_flags"
        " FROM deals d ORDER BY d.id DESC"
    ).fetchall()
    return render_template("deals/list.html", deals=deals, demos=DEMO_PRESETS, error=error, terms=TERMS), status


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


@bp.post("/demo", defaults={"preset": DEFAULT_DEMO})
@bp.post("/demo/<preset>")
def load_demo(preset):
    demo = DEMO_PRESETS.get(preset)
    if demo is None:
        abort(404)
    try:
        workbook, pdf = [(name, (DEMO_DIR / name).read_bytes()) for name in demo["files"]]
    except FileNotFoundError:
        return redirect(url_for("deals.deal_list", error="FinDash could not find the files for this demo."))

    connection = db()
    # Reset only earlier loads of this preset. Keep manual uploads with the same company name.
    connection.execute(
        "DELETE FROM deals WHERE company_name = ? AND EXISTS ("
        "SELECT 1 FROM audit_log WHERE deal_id = deals.id AND action = 'demo deal loaded')",
        (demo["company"],),
    )
    deal_id = create_deal(demo["company"], workbook, pdf, preset=preset)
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
    metrics, latest = key_metrics(connection, deal_id)
    uncalculated = {}
    for row in connection.execute("SELECT payload_json FROM audit_log WHERE deal_id = ? AND action = 'workbook parsed'", (deal_id,)):
        uncalculated.update(json.loads(row["payload_json"]).get("uncalculated_formulas", {}))

    return render_template(
        "deals/workspace.html",
        deal=deal, files=files, sheets=sheets, statement_types=STATEMENT_TYPES, statement_names=STATEMENT_NAMES,
        mappings=mappings, mapping_cells=mapping_cells, pending_by_item=pending_by_item,
        template=template(), statements=statements, periods=deal_periods(connection, deal_id),
        values=values_table(connection, deal_id), threshold=APPROVAL_THRESHOLD,
        flags=flag_view, flag_groups=FLAG_GROUPS, counts=counts, flag_titles={f["id"]: f["title"] for f in flags},
        addbacks=addback_summary(connection, deal_id), addback_categories=CATEGORY_NAMES,
        cards=compare_claims(connection, deal_id), metric_names=METRIC_NAMES,
        has_pdf=any(f["type"] == "pdf" for f in files),
        questions=questions, memo=memo, memo_row=memo_row, metrics=metrics, latest=latest,
        audit=list_entries(connection, deal_id),
        uncalculated=uncalculated, cells=cell_index(connection, deal_id), tabs=TABS, terms=TERMS,
        model_ready=groq_enabled(connection, deal_id),
        insights_ready=bool(configured_api_key()), max_question_length=MAX_QUESTION_LENGTH,
    )


@bp.post("/<int:deal_id>/insights")
def deal_insights(deal_id):
    connection = db()
    connection.execute("BEGIN")
    deal = get_deal(deal_id)
    body = request.get_json(silent=True)
    question = body.get("question") if isinstance(body, dict) else None
    if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_LENGTH:
        return jsonify(error=f"Enter a question of 1 to {MAX_QUESTION_LENGTH} characters."), 400
    if not configured_api_key():
        return jsonify(error="Deal Insights needs an OpenAI API key on the server."), 503
    evidence, sources = collect_evidence(connection, deal_id, question)
    connection.commit()
    if not sources:
        return jsonify(error="Add or approve financial data for this deal before you ask a question."), 422

    error = None
    try:
        reply = ask_insights(deal["company_name"], question.strip(), evidence)
        answer = validate_answer(reply, evidence, sources)
    except APITimeoutError:
        error = "OpenAI took too long to answer. Try again."
    except OpenAIError:
        error = "OpenAI could not answer this question. Try again."
    except ValueError:
        error = "FinDash could not verify the answer. Try a more specific question."

    # Start the audit write after the call so other deal requests can proceed.
    connection.execute("BEGIN IMMEDIATE")
    get_deal(deal_id)
    log(connection, deal_id, "llm", "llm call failed" if error else "llm call", {
        "prompt": "deal_insights", "model": FRONTIER_MODEL,
    })
    if error:
        return jsonify(error=error), 502
    return render_template("deals/insights_answer.html", **answer)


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
