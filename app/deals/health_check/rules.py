# feature 3: rules engine for the deal health check; no model calls here
# each rule is a small function that takes a Facts object and returns flags
# to add a rule, write a function and list it in RULES

import json
import os
from dataclasses import dataclass, field

from app.deals.audit.events import log
from app.deals.standardization.mapping import template, values_table

TIE_OUT_TOLERANCE = 0.005
RETAINED_EARNINGS_TOLERANCE = 0.05
EXPENSE_ITEMS = ("cost_of_goods_sold", "operating_expenses", "depreciation_amortization", "interest_expense", "taxes")


def swing_threshold():
    try:
        return float(os.environ.get("FINDASH_SWING_THRESHOLD", "0.20"))
    except ValueError:
        return 0.20


def fmt_money(value):
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1_000_000:
        return f"{sign}${value / 1_000_000:,.2f}M"
    if value >= 10_000:
        return f"{sign}${value / 1_000:,.0f}K"
    return f"{sign}${value:,.0f}"


def fmt_pct(ratio, places=0):
    return f"{ratio * 100:.{places}f}%"


def display(key):
    return template()[key]["display"]


@dataclass
class Facts:
    values: dict
    periods_by_statement: dict
    blank_cells: dict = field(default_factory=dict)

    def get(self, item, period):
        entry = self.values.get(item, {}).get(period)
        return entry["value"] if entry else None

    def cells(self, *pairs):
        ids = []
        for item, period in pairs:
            entry = self.values.get(item, {}).get(period)
            if entry:
                ids.extend(entry["cells"])
        return ids


def flag(rule_key, category, severity, title, detail, cells=(), refs=()):
    return {
        "rule_key": rule_key, "category": category, "severity": severity, "title": title,
        "detail": detail,
        "refs": [{"type": "cell", "id": cell_id} for cell_id in cells] + list(refs),
    }


def previous_period(period, periods):
    """The same period one year earlier, if the deal has it."""
    if period.startswith("FY"):
        candidate = f"FY{int(period[2:]) - 1}"
    else:
        candidate = f"{int(period[:4]) - 1}{period[4:]}"
    return candidate if candidate in periods else None


# ---- rules ----

def missing_fields(facts):
    # this is the quarterly review's missing line item check, applied to the standard template:
    # a required item with no value in a period its statement covers
    flags = []
    for key, item in template().items():
        if not item["required"]:
            continue
        for period in facts.periods_by_statement.get(item["statement"], []):
            if facts.get(key, period) is not None:
                continue
            blank = facts.blank_cells.get((key, period))
            flags.append(flag(
                f"missing:{key}:{period}", "missing", "high",
                f"{item['display']} missing for {period}",
                {"item": key, "period": period,
                 "explanation": f"{item['display']} is a required line and has no value for {period}."},
                refs=[blank] if blank else [],
            ))
    return flags


def gross_profit_tie_out(facts):
    flags = []
    for period in facts.periods_by_statement.get("income_statement", []):
        revenue, cost, gross = (facts.get(k, period) for k in ("revenue", "cost_of_goods_sold", "gross_profit"))
        if None in (revenue, cost, gross):
            continue
        # some workbooks show costs as negatives; either sign means a cost here
        expected = revenue - abs(cost)
        difference = gross - expected
        if abs(difference) > TIE_OUT_TOLERANCE * max(abs(expected), 1):
            flags.append(flag(
                f"tie_out:gross_profit:{period}", "tie_out", "high",
                f"Gross profit doesn't equal revenue minus cost of goods sold in {period} (off by {fmt_money(difference)})",
                {"period": period, "revenue": revenue, "cost_of_goods_sold": cost, "gross_profit": gross,
                 "expected_gross_profit": expected, "difference": difference},
                cells=facts.cells(("revenue", period), ("cost_of_goods_sold", period), ("gross_profit", period)),
            ))
    return flags


def balance_sheet_tie_out(facts):
    flags = []
    for period in facts.periods_by_statement.get("balance_sheet", []):
        assets, liabilities, equity = (facts.get(k, period) for k in ("total_assets", "total_liabilities", "total_equity"))
        if None in (assets, liabilities, equity):
            continue
        difference = assets - (liabilities + equity)
        if abs(difference) > TIE_OUT_TOLERANCE * max(abs(assets), 1):
            direction = "exceed" if difference > 0 else "fall short of"
            flags.append(flag(
                f"tie_out:balance:{period}", "tie_out", "high",
                f"Balance sheet doesn't balance in {period}: assets {direction} liabilities plus equity by {fmt_money(abs(difference))}",
                {"period": period, "total_assets": assets, "total_liabilities": liabilities, "total_equity": equity,
                 "difference": difference, "difference_pct": difference / assets if assets else None},
                cells=facts.cells(("total_assets", period), ("total_liabilities", period), ("total_equity", period)),
            ))
    return flags


def retained_earnings_tie_out(facts):
    flags = []
    periods = facts.periods_by_statement.get("balance_sheet", [])
    for period in periods:
        prior = previous_period(period, periods)
        if not prior:
            continue
        start, end, income = facts.get("retained_earnings", prior), facts.get("retained_earnings", period), facts.get("net_income", period)
        if None in (start, end, income):
            continue
        change = end - start
        if abs(change - income) > RETAINED_EARNINGS_TOLERANCE * max(abs(income), 1):
            flags.append(flag(
                f"tie_out:retained_earnings:{period}", "tie_out", "medium",
                f"Retained earnings moved {fmt_money(change)} in {period} but net income was {fmt_money(income)}",
                {"period": period, "prior_period": prior, "retained_earnings_start": start,
                 "retained_earnings_end": end, "change": change, "net_income": income,
                 "gap": change - income, "explanation": "Dividends or owner distributions may explain a gap."},
                cells=facts.cells(("retained_earnings", prior), ("retained_earnings", period), ("net_income", period)),
            ))
    return flags


def sheet_conflicts(facts):
    # the same item on two sheets (for example an income statement and a summary tab) must agree
    flags = []
    for key, periods in facts.values.items():
        for period, entry in periods.items():
            for alternate in entry.get("alternates", []):
                difference = alternate["value"] - entry["value"]
                if abs(difference) > TIE_OUT_TOLERANCE * max(abs(entry["value"]), 1):
                    flags.append(flag(
                        f"tie_out:sheets:{key}:{period}:{alternate['sheet']}", "tie_out", "high",
                        f"{display(key)} for {period} is {fmt_money(entry['value'])} on '{entry['sheet']}' but {fmt_money(alternate['value'])} on '{alternate['sheet']}'",
                        {"item": key, "period": period, "used_sheet": entry["sheet"], "used_value": entry["value"],
                         "other_sheet": alternate["sheet"], "other_value": alternate["value"], "difference": difference,
                         "explanation": f"FinDash uses '{entry['sheet']}' and does not add the two sheets together."},
                        cells=entry["cells"] + alternate["cells"],
                    ))
    return flags


def gross_margin(facts, period):
    revenue = facts.get("revenue", period)
    gross = facts.get("gross_profit", period)
    pairs = [("revenue", period), ("gross_profit", period)]
    if gross is None:
        cost = facts.get("cost_of_goods_sold", period)
        if cost is None:
            return None, []
        gross = (revenue or 0) - abs(cost)
        pairs = [("revenue", period), ("cost_of_goods_sold", period)]
    return (gross / revenue, pairs) if revenue else (None, [])


def ebitda_margin(facts, period):
    revenue, ebitda = facts.get("revenue", period), facts.get("ebitda", period)
    if not revenue or ebitda is None:
        return None, []
    return ebitda / revenue, [("revenue", period), ("ebitda", period)]


def swings(facts):
    threshold = swing_threshold()
    periods = facts.periods_by_statement.get("income_statement", [])
    flags = []
    for period in periods:
        prior = previous_period(period, periods)
        if not prior:
            continue

        def severity(change):
            return "high" if abs(change) > 2 * threshold else "medium"

        for name, key, measure in (
            ("Gross margin", "gross_margin", gross_margin),
            ("EBITDA margin", "ebitda_margin", ebitda_margin),
        ):
            (before, pairs_a), (after, pairs_b) = measure(facts, prior), measure(facts, period)
            if before is None or after is None or before == 0:
                continue
            change = (after - before) / abs(before)
            if abs(change) > threshold:
                verb = "fell" if after < before else "rose"
                flags.append(flag(
                    f"swing:{key}:{period}", "swing", severity(change),
                    f"{name} {verb} from {fmt_pct(before)} to {fmt_pct(after)} in {period}",
                    {"metric": key, "period": period, "prior_period": prior, "prior_value": before,
                     "value": after, "pct_change": change, "points_change": after - before},
                    cells=facts.cells(*pairs_a, *pairs_b),
                ))

        for key in ("revenue", *EXPENSE_ITEMS):
            before, after = facts.get(key, prior), facts.get(key, period)
            if before in (None, 0) or after is None:
                continue
            change = (after - before) / abs(before)
            if abs(change) > threshold:
                verb = "rose" if change > 0 else "fell"
                flags.append(flag(
                    f"swing:{key}:{period}", "swing", severity(change),
                    f"{display(key)} {verb} {fmt_pct(abs(change))} in {period} ({fmt_money(before)} to {fmt_money(after)})",
                    {"metric": key, "period": period, "prior_period": prior, "prior_value": before,
                     "value": after, "pct_change": change},
                    cells=facts.cells((key, prior), (key, period)),
                ))
    return flags


RULES = (missing_fields, gross_profit_tie_out, balance_sheet_tie_out, retained_earnings_tie_out, sheet_conflicts, swings)


# ---- running the rules ----

def periods_by_statement(db, deal_id):
    result = {}
    for row in db.execute(
        "SELECT DISTINCT st.statement_type, c.period FROM cells c JOIN files f ON f.id = c.file_id"
        " JOIN sheet_types st ON st.file_id = c.file_id AND st.sheet_name = c.sheet_name"
        " WHERE f.deal_id = ? AND c.period IS NOT NULL",
        (deal_id,),
    ):
        result.setdefault(row["statement_type"], set()).add(row["period"])
    return {statement: sorted(periods) for statement, periods in result.items()}


def blank_cells(db, deal_id):
    """Where a mapped row has no number for a period, point at the empty cell."""
    blanks = {}
    columns = {}
    for row in db.execute(
        "SELECT c.file_id, c.sheet_name, c.period, c.col_num FROM cells c JOIN files f ON f.id = c.file_id"
        " WHERE f.deal_id = ? AND c.period IS NOT NULL GROUP BY c.file_id, c.sheet_name, c.period",
        (deal_id,),
    ):
        columns.setdefault((row["file_id"], row["sheet_name"]), {})[row["period"]] = row["col_num"]
    from openpyxl.utils import get_column_letter

    for mapping in db.execute(
        "SELECT m.*, (SELECT MIN(row_num) FROM cells c WHERE c.file_id = m.file_id AND c.sheet_name = m.sheet_name"
        " AND c.row_label = m.source_row_label) AS row_num FROM mappings m WHERE m.deal_id = ? AND m.standard_line_item IS NOT NULL",
        (deal_id,),
    ):
        for period, col in columns.get((mapping["file_id"], mapping["sheet_name"]), {}).items():
            blanks.setdefault((mapping["standard_line_item"], period), {
                "type": "blank", "file_id": mapping["file_id"], "sheet": mapping["sheet_name"],
                "cell_ref": f"{get_column_letter(col)}{mapping['row_num']}",
                "label": mapping["source_row_label"], "period": period,
            })
    return blanks


def load_facts(db, deal_id):
    return Facts(values_table(db, deal_id), periods_by_statement(db, deal_id), blank_cells(db, deal_id))


def sync_flags(db, deal_id, categories, new_flags):
    """Save the flags for some categories; keep ids and analyst statuses for flags that still fire."""
    keep = set()
    for item in new_flags:
        keep.add(item["rule_key"])
        existing = db.execute(
            "SELECT id FROM flags WHERE deal_id = ? AND rule_key = ?", (deal_id, item["rule_key"])
        ).fetchone()
        values = (item["category"], item["severity"], item["title"],
                  json.dumps(item["detail"], default=str), json.dumps(item["refs"]))
        if existing:
            db.execute(
                "UPDATE flags SET category = ?, severity = ?, title = ?, detail_json = ?, source_refs = ? WHERE id = ?",
                (*values, existing["id"]),
            )
        else:
            db.execute(
                "INSERT INTO flags (deal_id, rule_key, category, severity, title, detail_json, source_refs) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (deal_id, item["rule_key"], *values),
            )
            log(db, deal_id, "system", "flag raised", {"rule_key": item["rule_key"], "title": item["title"], "severity": item["severity"]})
    placeholders = ",".join("?" * len(categories))
    for stale in db.execute(
        f"SELECT id, rule_key, title FROM flags WHERE deal_id = ? AND category IN ({placeholders})",
        (deal_id, *categories),
    ).fetchall():
        if stale["rule_key"] not in keep:
            db.execute("DELETE FROM flags WHERE id = ?", (stale["id"],))
            log(db, deal_id, "system", "flag cleared", {"rule_key": stale["rule_key"], "title": stale["title"]})


def run_health_check(db, deal_id):
    facts = load_facts(db, deal_id)
    flags = [item for rule in RULES for item in rule(facts)]
    sync_flags(db, deal_id, ("missing", "tie_out", "swing"), flags)
    return flags
