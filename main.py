from decimal import Decimal, InvalidOperation
from io import BytesIO
from os import getenv
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import pandas as pd
from flask import Flask, render_template, request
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
from evidence import Assistant, Fact, money
from standardization import quarterly_figures, split_source


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
app.jinja_env.filters["money"] = money

FINDING_GROUPS = (
    ("Missing period", "Missing quarters"),
    ("Missing item", "Missing line items"),
    ("Conflict", "Conflicting amounts"),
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


# start with an empty workspace and run an audit only after files arrive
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
        groups=[
            (title, [issue for issue in audit.issues if issue["Type"] == kind])
            for kind, title in FINDING_GROUPS
        ],
        figures=figures,
        default_figure=default_figure,
        review=audit.input_review.to_dict("records"),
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
