from collections import Counter
from decimal import Decimal, InvalidOperation
from io import BytesIO
from os import getenv
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import pandas as pd
from flask import Flask, render_template, request, send_file
from openai import OpenAIError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from diligence import (
    REQUIRED_ITEMS,
    TOLERANCE,
    alias_to_item,
    audit_uploads,
    draft_follow_up,
    normalize_label,
    run_audit,
)
from evidence import Assistant, Fact, money
from standardization import quarterly_figures, split_source


DATA = Path(__file__).with_name("data")
DEMOS = {
    "shared": DATA / "FinDash Integrated Demo.xlsx",
    "mvp": DATA / "Harbor_Toolworks_Prototype_1_Excel_Demo.xlsx",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
app.jinja_env.filters["money"] = money


# keep the original workbook row numbers when we turn notes into evidence
def workbook_notes(workbook_input):
    workbook = load_workbook(
        workbook_input, read_only=True, data_only=True, keep_links=False
    )
    try:
        if "Management Notes" not in workbook.sheetnames:
            return []
        rows = workbook["Management Notes"].iter_rows(
            min_row=2, max_col=4, values_only=True
        )
        return [
            Fact(
                kind="note",
                cite=f"Management Notes!D{number}",
                period=str(period or "").strip().upper(),
                item=alias_to_item.get(normalize_label(label), str(label or "")),
                label=str(topic or ""),
                text=str(note),
            )
            for number, (period, label, topic, note) in enumerate(rows, 2)
            if note
        ]
    finally:
        workbook.close()


# give the assistant the same normalized rows and source references the analyst sees
def evidence_for_workbook(audit, workbook_input):
    facts = []
    for row in audit.source_rows.to_dict("records"):
        source, cite = split_source(row["Source"])
        value = row["USD"]
        has_value = pd.notna(value)
        facts.append(
            Fact(
                kind="figure" if has_value else "missing",
                cite=cite,
                period=row["Period"],
                item=row["Line item"],
                label=row["Original label"],
                value=float(value) if has_value else None,
                source=source,
            )
        )
    if workbook_input is not None:
        facts.extend(workbook_notes(workbook_input))
    return facts


# reuse the same form for an audit a follow up draft and a workbook question
@app.route("/", methods=["GET", "POST"])
def home():
    action = request.form.get("action", "audit")
    source = request.form.get("source", "shared")
    start = request.form.get("start", "").strip().upper()
    end = request.form.get("end", "").strip().upper()
    tolerance_text = request.form.get("tolerance", str(TOLERANCE))
    question = request.form.get("question", "").strip()
    use_model = request.form.get("use_model") == "yes"

    page = {
        "source": source,
        "start": start,
        "end": end,
        "tolerance": tolerance_text,
        "question": question,
        "use_model": use_model,
        "can_draft": bool(getenv("OPENAI_API_KEY")),
        "can_answer": bool(getenv("GROQ_API_KEY")),
    }
    try:
        tolerance = Decimal(tolerance_text)
        if not tolerance.is_finite() or tolerance < 0:
            raise ValueError("Enter a conflict tolerance of zero or more.")

        # keep uploads only for this request and remove the temporary audit copy after use
        if source == "upload":
            upload = request.files.get("workbook")
            if not upload or not upload.filename:
                raise ValueError("Choose an Excel or CSV file to audit.")
            content = upload.read()
            audit = audit_uploads(
                [(upload.filename, content)],
                start=start or None,
                end=end or None,
                tolerance=tolerance,
            )
            workbook_input = (
                BytesIO(content) if upload.filename.lower().endswith(".xlsx") else None
            )
        else:
            workbook_input = DEMOS.get(source)
            if workbook_input is None:
                raise ValueError("Choose a file source from the list.")
            audit = run_audit(
                [workbook_input],
                start=start or None,
                end=end or None,
                tolerance=tolerance,
            )
    except InvalidOperation:
        return (
            render_template(
                "index.html", **page, error="Enter a valid conflict tolerance."
            ),
            400,
        )
    except (BadZipFile, InvalidFileException, ParseError):
        return (
            render_template(
                "index.html",
                **page,
                error="FinDash could not read this Excel workbook.",
            ),
            400,
        )
    except (OSError, ValueError) as error:
        return render_template("index.html", **page, error=str(error)), 400

    page.update(
        audit=audit,
        counts=Counter(issue["Type"] for issue in audit.issues),
        figures=quarterly_figures(audit),
        accounts=REQUIRED_ITEMS,
        review=audit.input_review.to_dict("records"),
        follow_up=draft_follow_up(audit.issues),
    )

    # call a model only after the analyst asks for wording
    if action == "draft":
        try:
            page["follow_up"] = draft_follow_up(audit.issues, use_model=True)
        except (RuntimeError, ValueError):
            page["draft_error"] = (
                "The model could not draft a follow-up. The local draft is available."
            )
    elif action == "ask":
        if not question or len(question) > 400:
            page["answer_error"] = "Enter a question of 400 characters or fewer."
        else:
            facts = evidence_for_workbook(audit, workbook_input)
            try:
                page["answer"] = Assistant(facts, use_model=use_model).ask(question)
            except OpenAIError:
                # keep the evidence visible when the model service cannot reply
                page["answer"] = Assistant(facts).ask(question)
                page["answer_error"] = (
                    "The model could not answer. FinDash shows the workbook evidence."
                )

    return render_template("index.html", **page)


# let the analyst open the exact demo workbook named in the citations
@app.get("/demo/<source>")
def demo_file(source):
    if source not in DEMOS:
        return "Choose a demo workbook.", 404
    return send_file(DEMOS[source], as_attachment=True)


@app.errorhandler(413)
def large_upload(_error):
    return (
        render_template(
            "index.html",
            source="upload",
            tolerance=str(TOLERANCE),
            error="Use a file smaller than 10 MB.",
        ),
        413,
    )
