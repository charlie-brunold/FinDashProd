# read quarterly statements audit discrepancies and draft client follow ups

# class 2 demo 2 4 bag of words model
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import csv
import json
import os
import re

import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

REQUIRED_ITEMS = (
    "Revenue",
    "Cost of Goods Sold",
    "Operating Expenses",
    "Interest Expense",
)
TOLERANCE = Decimal("1.00")
FRONTIER_MODEL = "gpt-5.2"


# class 2 demo 2 1 and 2 2 regex and text cleaning for quarter and account labels
# class 2 demo 2 4 tf idf feature extraction
# class 6 demo 2 6 6 2 compare vectors with cosine similarity
# class 10 demo 10 3 1 combine tf idf and cosine similarity to rank matches
# excel parsing cell references and exact dollar parsing were added for findash

# group common spreadsheet labels
ALIASES = {
    "Revenue": ("Sales", "Total Revenue", "Net Sales", "Total Sales", "Net Revenue"),
    "Cost of Goods Sold": ("COGS", "Cost of Sales", "Total Cost of Goods Sold"),
    "Operating Expenses": ("OpEx", "Operating Costs", "Total Operating Expenses"),
    "Interest Expense": (
        "Financing Expense",
        "Interest Costs",
        "Total Interest Expense",
    ),
}
PERIOD_FORMAT = re.compile(r"(?!0000)[0-9]{4}-Q[1-4]")
AMOUNT_FORMAT = re.compile(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?")


def normalize_label(label):
    # compare the words in labels without differences in case or punctuation
    return re.sub(r"[^a-z0-9]+", " ", str(label).casefold()).strip()


alias_to_item = {
    normalize_label(alias): item
    for item, synonyms in ALIASES.items()
    for alias in (item, *synonyms)
}
# compare short pieces of each label
vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4))
alias_vectors = vectorizer.fit_transform(list(alias_to_item))


def suggest_item(label):
    # show a close label in the review queue without accepting it as a match
    scores = cosine_similarity(
        vectorizer.transform([normalize_label(label)]), alias_vectors
    )[0]
    best = scores.argmax()
    if scores[best] >= 0.35:
        return f"{alias_to_item[list(alias_to_item)[best]]} (similarity {scores[best]:.2f})"
    return ""


def parse_amount(value):
    # these values represent a missing amount
    if value is None or str(value).strip().casefold() in {"", "-", "—", "n/a", "na"}:
        return None
    text = str(value).strip()
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1].strip()
    text = re.sub(r"^(-?)\$\s*", r"\1", text)
    if not AMOUNT_FORMAT.fullmatch(text):
        raise ValueError("Use a USD number with up to two decimal places.")
    # decimal keeps cents exact for the conflict tolerance check
    return Decimal(text.replace(",", ""))


def iter_source_rows(path):
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            for row in reader:
                yield reader.line_num, row, f"{path.name}, line {reader.line_num}"
        return
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"{path.name}: use CSV or XLSX.")
    # read the stored values so spreadsheet formulas never run during an audit
    workbook = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        if "Income Statement" not in workbook.sheetnames:
            raise ValueError(f"{path.name}: missing the Income Statement worksheet.")
        # read both sources when possible so conflicting figures can be compared
        headers = ("period", "line_item", "amount")
        for sheet_name in ("Income Statement", "Management Summary"):
            if sheet_name not in workbook.sheetnames:
                continue
            worksheet = workbook[sheet_name]
            rows = enumerate(worksheet.values, start=1)
            header_row, header = next(rows, (1, ()))
            labels = tuple(str(value).strip().casefold() for value in header)
            long_layout = labels[:3] == headers
            year_columns = [
                (index, value)
                for index, value in enumerate(labels[2:], start=2)
                if re.fullmatch(r"(?!0000)[0-9]{4}", value)
            ]
            year_layout = labels[:2] in {
                ("quarter", "line item"),
                ("quarter", "line_item"),
            } and bool(year_columns)
            if not long_layout and not year_layout:
                if sheet_name == "Management Summary":
                    continue
                raise ValueError(
                    f"{path.name}: expected period,line_item,amount or Quarter,Line item,YYYY,… in {sheet_name}."
                )
            if year_layout and len({year for _, year in year_columns}) != len(
                year_columns
            ):
                raise ValueError(
                    f"{path.name}: duplicate year columns in {sheet_name}."
                )
            if sheet_name == "Income Statement":
                yield header_row, headers, f"{path.name} · {sheet_name}!A{header_row}"
            for row_number, row in rows:
                prefix = f"{path.name} · {sheet_name}!"
                if long_layout:
                    yield row_number, row[:3], f"{prefix}A{row_number}:C{row_number}"
                    continue
                # turn each year column into a quarter record
                quarter, label = row[:2]
                for index, year in year_columns:
                    amount = row[index]
                    if amount is None and (
                        label is None or sheet_name == "Management Summary"
                    ):
                        continue
                    period = f"{year}-{str(quarter or '').strip().upper()}"
                    source = f"{prefix}{get_column_letter(index + 1)}{row_number}"
                    yield row_number, (period, label, amount), source
    finally:
        workbook.close()


def load_records(paths):
    records, review = [], []
    if not paths or len({path.name for path in paths}) != len(paths):
        raise ValueError("Provide at least one input file and use distinct filenames.")
    for path in paths:
        rows = iter_source_rows(path)
        header = next(rows, (0, (), str(path)))
        if [str(value).strip().casefold() for value in header[1]] != [
            "period",
            "line_item",
            "amount",
        ]:
            raise ValueError(f"{header[2]}: expected headers period,line_item,amount.")
        for _, row, source in rows:
            if all(value is None or str(value).strip() == "" for value in row):
                continue
            if len(row) != 3:
                review.append(
                    {
                        "Source": source,
                        "Issue": "Expected three fields",
                        "Original label": "",
                        "Suggestion": "",
                    }
                )
                continue
            period, label, raw_amount = row
            period = str(period or "").strip().upper()
            label = str(label or "").strip()
            item = alias_to_item.get(normalize_label(label))
            reason = None
            if not PERIOD_FORMAT.fullmatch(period):
                reason = "Invalid period"
            elif item is None:
                reason = "Unmapped line item"
            else:
                try:
                    amount = parse_amount(raw_amount)
                except ValueError:
                    reason = "Invalid USD amount"
            # put invalid values and ambiguous labels in the analyst review table
            if reason:
                review.append(
                    {
                        "Source": source,
                        "Issue": reason,
                        "Original label": label,
                        "Suggestion": (
                            suggest_item(label)
                            if reason == "Unmapped line item"
                            else ""
                        ),
                    }
                )
                continue
            records.append(
                {
                    "Period": period,
                    "Line item": item,
                    "USD": amount,
                    "Original label": label,
                    "Source": source,
                }
            )
    return records, review


# class 2 demo 2 4 bag of words model pandas dataframe used here for the coverage grid


def dollars(amount):
    return f"USD {amount:,.2f}"


# build the list of quarters the client was expected to provide
def audit_periods(records, explicit=None, start=None, end=None):
    if explicit is not None:
        if start is not None or end is not None:
            raise ValueError("Use EXPECTED_PERIODS or the audit bounds.")
        return tuple(explicit)
    observed = sorted({row["Period"] for row in records})
    if not observed and (start is None or end is None):
        raise ValueError(
            "No recognized periods. Check the input or set both audit bounds."
        )
    first = start if start is not None else observed[0]
    last = end if end is not None else observed[-1]
    if not all(
        isinstance(period, str) and PERIOD_FORMAT.fullmatch(period)
        for period in (first, last)
    ):
        raise ValueError("Audit bounds must use YYYY-Q1 through YYYY-Q4.")
    if first > last:
        raise ValueError("AUDIT_START must be on or before AUDIT_END.")
    # number quarters consecutively so the range includes empty quarters and entire missing years
    first_index = int(first[:4]) * 4 + int(first[-1]) - 1
    last_index = int(last[:4]) * 4 + int(last[-1]) - 1
    return tuple(
        f"{index // 4:04d}-Q{index % 4 + 1}"
        for index in range(first_index, last_index + 1)
    )


def check_coverage(records, periods, required_items, tolerance):
    if (
        not periods
        or len(set(periods)) != len(periods)
        or any(not PERIOD_FORMAT.fullmatch(p) for p in periods)
    ):
        raise ValueError(
            "Expected periods must be unique and use YYYY-Q1 through YYYY-Q4."
        )
    if (
        not required_items
        or len(set(required_items)) != len(required_items)
        or set(required_items) - ALIASES.keys()
    ):
        raise ValueError("Required items must be unique and present in ALIASES.")
    if not Decimal(str(tolerance)).is_finite() or tolerance < 0:
        raise ValueError("Tolerance must be zero or positive.")

    # keep every source row for the same period and normalized account name
    grouped = defaultdict(list)
    periods_with_values = set()
    for row in records:
        grouped[(row["Period"], row["Line item"])].append(row)
        if row["USD"] is not None:
            periods_with_values.add(row["Period"])

    matrix = pd.DataFrame(index=required_items, columns=periods)
    matrix.index.name = "Required line item"
    issues = []

    def add_issue(kind, period, items, evidence, difference=None):
        issues.append(
            {
                "ID": f"FD-{len(issues) + 1:02d}",
                "Type": kind,
                "Period": period,
                "Line items": ", ".join(items),
                "Evidence": evidence,
                "Difference (USD)": difference,
            }
        )

    for period in periods:
        # a quarter with no reported amounts gets one issue for the whole statement
        if period not in periods_with_values:
            matrix.loc[:, period] = "Missing period"
            blank_sources = [
                row["Source"]
                for item in required_items
                for row in grouped[(period, item)]
            ]
            evidence = "No recognized amounts across the sources."
            if blank_sources:
                evidence += " Blank cells: " + " | ".join(blank_sources)
            add_issue("Missing period", period, required_items, evidence)
            continue

        for item in required_items:
            rows = grouped[(period, item)]
            reported = [row for row in rows if row["USD"] is not None]
            # if the quarter has other data flag only the missing account
            if not reported:
                matrix.loc[item, period] = "Missing item"
                evidence = "No source row for the required item."
                if rows:
                    evidence = "Blank amounts: " + " | ".join(
                        row["Source"] for row in rows
                    )
                add_issue("Missing item", period, [item], evidence)
                continue

            # compare the largest and smallest reported amounts across all sources
            amounts = [row["USD"] for row in reported]
            difference = max(amounts) - min(amounts)
            if difference > tolerance:
                matrix.loc[item, period] = "Conflict"
                evidence = " | ".join(
                    f"{dollars(row['USD'])} at {row['Source']}" for row in reported
                )
                add_issue("Conflict", period, [item], evidence, difference)
            else:
                matrix.loc[item, period] = "Covered"

    return matrix, issues


# class 11 demo 11 1 and 11 1 1 openai client and chat completions messages
# class 11 demo 11 1 2 c and 11 6 prompt for json and draft a professional email from supplied facts
# findash adds an issue specific request format validation and local source citations

# these templates let the demo draft a follow up locally
QUESTIONS = {
    "Missing period": "Could you send the quarterly income statement covering the requested line items?",
    "Missing item": "Could you provide the missing amount for the requested line item?",
    "Conflict": "Could you confirm which reported amount is correct and explain the difference?",
}


def generate_wording(issues, model, api_key=None):
    # import the client only when the optional api feature is used
    try:
        from openai import APIConnectionError, APITimeoutError, OpenAI, OpenAIError
    except ImportError as error:
        raise RuntimeError(
            "Install the packages in requirements.txt to enable model wording."
        ) from error

    api_key = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("Set the OpenAI API key on the server.")
    # send the model issue labels and dates add the raw figures and citations locally
    summaries = [
        {field: issue[field] for field in ("ID", "Type", "Period", "Line items")}
        for issue in issues
    ]
    prompt = (
        "You help a finance team draft client follow-ups. Write one short, polite question per issue. "
        "For missing data, ask the client to provide it. For conflicts, ask which figure is correct "
        "and what caused the difference. Use only the facts provided. The evidence will be attached separately. "
        'Return a JSON object with a "requests" list. Each list entry must contain "id" and "question". '
        "Copy each issue ID exactly.\n\n"
        f"Issues:\n{json.dumps(summaries)}"
    )
    messages = [{"role": "user", "content": prompt}]
    try:
        # return control to the analyst if the model cannot respond promptly
        with OpenAI(api_key=api_key, timeout=20, max_retries=0) as client:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                store=False,
            )
    except APITimeoutError as error:
        raise RuntimeError("OpenAI took too long to respond.") from error
    except APIConnectionError as error:
        raise RuntimeError("FinDash could not reach OpenAI.") from error
    except OpenAIError as error:
        # show a useful error without exposing provider details or credentials
        messages = {
            400: "OpenAI could not process the request.",
            401: "OpenAI rejected the API key. Check the key in Railway.",
            403: "The OpenAI key does not have access to the selected model.",
            404: "OpenAI could not find the selected model.",
            429: "OpenAI reached a usage limit. Check the project quota and billing.",
        }
        raise RuntimeError(
            messages.get(
                getattr(error, "status_code", None),
                "OpenAI could not prepare the draft.",
            )
        ) from error
    if not response.choices:
        raise ValueError("The API did not return a complete draft.")
    choice = response.choices[0]
    if choice.finish_reason != "stop" or not choice.message.content:
        raise ValueError("The API did not return a complete draft.")

    # only use the model draft when it gives one usable question per issue
    try:
        result = json.loads(choice.message.content)
    except json.JSONDecodeError as error:
        raise ValueError("OpenAI returned a draft FinDash could not read.") from error
    suggestions = result.get("requests") if isinstance(result, dict) else None
    ids = {issue["ID"] for issue in summaries}
    if not isinstance(suggestions, list) or len(suggestions) != len(ids):
        raise ValueError("The API draft must provide exactly one request per issue.")
    wording = {}
    for entry in suggestions:
        if not isinstance(entry, dict):
            raise ValueError("Each request must contain an issue ID and a question.")
        issue_id, question = entry.get("id"), entry.get("question")
        if not isinstance(issue_id, str) or issue_id not in ids or issue_id in wording:
            raise ValueError("The API draft must use each issue ID exactly once.")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("Each issue needs a nonempty question.")
        wording[issue_id] = question.strip()
    return wording


def draft_follow_up(issues, use_model=False, model=FRONTIER_MODEL, api_key=None):
    if not issues:
        return (
            "No client follow-up for the configured coverage and reconciliation checks."
        )
    wording = (
        generate_wording(issues, model, api_key=api_key)
        if use_model
        else {issue["ID"]: QUESTIONS[issue["Type"]] for issue in issues}
    )
    lines = [
        "Subject: Follow-up on quarterly income statements",
        "",
        "Hi Finance Team,",
        "",
        "Could you help us close the following items from our income statement review?",
        "",
    ]
    for issue in issues:
        lines.extend(
            [
                f"- {issue['Period']} · {issue['Line items']}",
                f"  {wording[issue['ID']]}",
                f"  Review detail: {issue['Evidence']}",
                "",
            ]
        )
    return "\n".join(lines + ["Thank you,"])


# class 2 demo 2 4 bag of words model display results in pandas tables
# the seven year workbook annual audit summary and csv exports were added for findash


@dataclass
class Audit:
    files: tuple[str, ...]
    periods: tuple[str, ...]
    coverage: pd.DataFrame
    issues: list[dict]
    input_review: pd.DataFrame
    source_rows: pd.DataFrame


# load the selected workbook and run the checks across the expected date range
def run_audit(paths, start=None, end=None, tolerance=TOLERANCE, explicit=None):
    records, review = load_records(paths)
    periods = audit_periods(records, explicit=explicit, start=start, end=end)
    coverage, issues = check_coverage(records, periods, REQUIRED_ITEMS, tolerance)
    return Audit(
        files=tuple(path.name for path in paths),
        periods=periods,
        coverage=coverage,
        issues=issues,
        input_review=pd.DataFrame(
            review, columns=["Source", "Issue", "Original label", "Suggestion"]
        ),
        source_rows=pd.DataFrame(
            records, columns=["Period", "Line item", "USD", "Original label", "Source"]
        ),
    )


def audit_uploads(files, **options):
    with TemporaryDirectory() as directory:
        paths = []
        used = set()
        for name, content in files:
            if (
                not name
                or "/" in name
                or "\\" in name
                or Path(name).suffix.lower() not in {".csv", ".xlsx"}
            ):
                raise ValueError("Choose files ending in .xlsx or .csv.")
            if name.casefold() in used:
                raise ValueError("Upload files with distinct filenames.")
            used.add(name.casefold())
            path = Path(directory) / name
            path.write_bytes(content)
            paths.append(path)
        return run_audit(paths, **options)
