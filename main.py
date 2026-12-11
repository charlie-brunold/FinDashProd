from csv import DictWriter
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from os import getenv
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import pandas as pd
from flask import Flask, Response, render_template, request, send_file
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
)
from deals import bp as deals_blueprint
from evidence import Assistant, Fact, money
from standardization import quarterly_figures, split_source


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
app.jinja_env.filters["money"] = money
# the deal workspace lives at /deals and keeps its own sqlite data; this page stays stateless
app.register_blueprint(deals_blueprint)

FINDING_GROUPS = (
    ("Conflict", "conflict", "Conflicting amounts"),
    ("Missing period", "missing", "Missing quarters"),
    ("Missing item", "incomplete", "Missing line items"),
)
SAMPLE_WORKBOOK = Path(__file__).with_name("data") / "FinDash Integrated Demo.xlsx"


def review_overview(audit):
    groups = [
        {
            "id": group_id,
            "title": title,
            "issues": [issue for issue in audit.issues if issue["Type"] == kind],
        }
        for kind, group_id, title in FINDING_GROUPS
    ]
    quarter_states = {}
    for group in groups:
        for issue in group["issues"]:
            quarter_states.setdefault(issue["Period"], group["id"])

    years = {}
    for period in audit.periods:
        cells = years.setdefault(period[:4], [None] * 4)
        cells[int(period[-1]) - 1] = (period, quarter_states.get(period, "reported"))
    return {
        "groups": groups,
        "years": list(years.items()),
        "reported": len(audit.periods) - len(groups[1]["issues"]),
        "expected": len(audit.periods),
        "findings": len(audit.issues),
        "flagged_quarters": len(quarter_states),
    }


def csv_download(filename, records, fields):
    output = StringIO(newline="")
    writer = DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for record in records:
        row = {}
        for field in fields:
            value = record[field]
            # Preserve literal workbook labels when a CSV is opened in Excel.
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                value = "'" + value
            row[field] = value if pd.notna(value) else ""
        writer.writerow(row)
    return Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# keep the original workbook row numbers and identify the file when there are several
def workbook_notes(name, content, include_filename):
    if not name.lower().endswith(".xlsx"):
        return []
    workbook = load_workbook(
        BytesIO(content), read_only=True, data_only=True, keep_links=False
    )
    try:
        if "Management Notes" not in workbook.sheetnames:
            return []
        rows = workbook["Management Notes"].iter_rows(
            min_row=2, max_col=4, values_only=True
        )
        prefix = f"{name} · " if include_filename else ""
        return [
            Fact(
                kind="note",
                cite=f"{prefix}Management Notes!D{number}",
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
def evidence_for_workbook(audit, files):
    include_filename = len(files) > 1
    facts = []
    for row in audit.source_rows.to_dict("records"):
        source, cite = split_source(row["Source"], include_filename)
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
    for name, content in files:
        facts.extend(workbook_notes(name, content, include_filename))
    return facts


# return only actions that refer to periods in the review
def suggested_questions(audit):
    last_conflict = next(
        (issue for issue in reversed(audit.issues) if issue["Type"] == "Conflict"),
        None,
    )
    if last_conflict:
        item = last_conflict["Line items"].lower()
        period = last_conflict["Period"]
        return [
            f"What was {period} {item}?",
            f"Why do the {period} {item} figures differ?",
        ]

    reported = audit.source_rows[audit.source_rows["USD"].notna()]
    reported = reported[reported["Period"].isin(audit.periods)].sort_values("Period")
    if reported.empty:
        return [f"What was reported in {audit.periods[-1]}?"]
    first, last = reported.iloc[0], reported.iloc[-1]
    prompts = [f"What was {last['Period']} {last['Line item'].lower()}?"]
    if first["Period"] != last["Period"]:
        prompts.append(f"Compare {first['Period']} and {last['Period']}.")
    return prompts


def error_response(message, status=400):
    return render_template("index.html", error=message), status


@app.get("/sample-workbook")
def download_sample():
    return send_file(SAMPLE_WORKBOOK, as_attachment=True)


@app.route("/", methods=["GET", "POST"])
def home():
    if request.method == "GET":
        return render_template("index.html")

    action = request.form.get("action", "audit")
    start = request.form.get("start", "").strip().upper()
    end = request.form.get("end", "").strip().upper()
    tolerance_text = request.form.get("tolerance") or str(TOLERANCE)

    try:
        tolerance = Decimal(tolerance_text)
        if not tolerance.is_finite() or tolerance < 0:
            raise ValueError("Enter a conflict threshold of zero or more.")
        files = [
            (upload.filename, upload.read())
            for upload in request.files.getlist("workbook")
            if upload.filename
        ]
        if not files:
            raise ValueError("Choose an Excel or CSV file to start a review.")

        # the audit removes its temporary copy before sending the response
        audit = audit_uploads(
            files, start=start or None, end=end or None, tolerance=tolerance
        )
    except InvalidOperation:
        return error_response("Enter a valid conflict threshold.")
    except (BadZipFile, InvalidFileException, ParseError):
        return error_response("FinDash could not read one of the Excel files.")
    except (OSError, ValueError) as error:
        return error_response(str(error))

    # send a small response so the chat and other open sections stay in place
    if action == "ask":
        return answer_question(audit, files, tolerance)
    if action in ("draft", "draft_openai"):
        return render_draft(audit.issues, use_model=action == "draft_openai")
    if action == "export_findings":
        return csv_download(
            "findash-findings.csv", audit.issues,
            ("ID", "Type", "Period", "Line items", "Difference (USD)", "Evidence"),
        )
    if action == "export_figures":
        rows = audit.source_rows
        return csv_download(
            "findash-standardized-figures.csv",
            rows[rows["Period"].isin(audit.periods)].to_dict("records"),
            ("Period", "Line item", "USD", "Original label", "Source"),
        )

    figures = quarterly_figures(audit)
    default_figure = next(
        (
            row["period"]
            for row in reversed(figures)
            if any(figure["amount"] is not None for figure in row["figures"])
        ),
        audit.periods[-1],
    )
    return render_template(
        "index.html",
        audit=audit,
        overview=review_overview(audit),
        figures=figures,
        default_figure=default_figure,
        review=audit.input_review.to_dict("records"),
        mappings=(
            audit.source_rows[audit.source_rows["Period"].isin(audit.periods)]
            .groupby(["Line item", "Original label"], sort=True)
            .size()
            .reset_index(name="Rows")
            .to_dict("records")
        ),
        accounts=REQUIRED_ITEMS,
        prompts=suggested_questions(audit),
        start=start,
        end=end,
        tolerance=tolerance_text,
        can_draft=bool(getenv("OPENAI_API_KEY", "").strip()),
        can_answer=bool(getenv("GROQ_API_KEY", "").strip()),
    )


def answer_question(audit, files, tolerance):
    question = request.form.get("question", "").strip()
    if not question or len(question) > 400:
        return error_response("Enter a question of 400 characters or fewer.")

    previous_scope = request.form.get("previous_scope", "")[:400]
    use_model = request.form.get("use_model") == "yes"
    try:
        facts = evidence_for_workbook(audit, files)
    except (BadZipFile, InvalidFileException, ParseError, OSError, ValueError):
        return error_response("FinDash could not read the workbook notes.")

    # keep workbook evidence available if the model service cannot reply
    note = ""
    try:
        answer = Assistant(facts, use_model=use_model, tolerance=tolerance).ask(
            question, previous_scope
        )
    except OpenAIError:
        answer = Assistant(facts, tolerance=tolerance).ask(question, previous_scope)
        note = "Groq could not answer. The workbook evidence is below."

    parsed = answer.parsed
    scope = " ".join([*parsed.periods, *map(str, parsed.years), *parsed.items])
    return render_template(
        "response.html",
        answer=answer,
        answer_note=note,
        scope=scope if answer.evidence else "",
    )


def render_draft(issues, use_model):
    if not issues:
        return error_response("There are no findings to include in a client request.")

    # the standard draft stays usable if openai rejects or times out on the request
    draft_note = ""
    try:
        draft = draft_follow_up(issues, use_model=use_model)
        draft_status = (
            "Draft ready from OpenAI" if use_model else "Standard draft ready"
        )
    except (RuntimeError, ValueError) as error:
        draft = draft_follow_up(issues)
        draft_status = "Standard draft ready"
        draft_note = str(error)

    return render_template(
        "response.html", draft=draft, draft_status=draft_status, draft_note=draft_note
    )


@app.errorhandler(413)
def large_upload(_error):
    return error_response("Choose files that total less than 10 MB.", 413)
