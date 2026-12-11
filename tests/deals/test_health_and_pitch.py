# health check, add-back and pitch rules: all deterministic code

import pytest

from app.deals.health_check.rules import (
    Facts, balance_sheet_tie_out, gross_profit_tie_out, missing_fields, retained_earnings_tie_out, swings,
)
from app.deals.pitch_vs_reality.claims import offline_claims, quote_on_page


def facts(values, income=("FY2024", "FY2025"), balance=()):
    table = {
        item: {period: {"value": value, "cells": [hash((item, period)) % 1000]} for period, value in periods.items()}
        for item, periods in values.items()
    }
    by_statement = {"income_statement": list(income)}
    if balance:
        by_statement["balance_sheet"] = list(balance)
    return Facts(table, by_statement)


BASE = {
    "revenue": {"FY2024": 100.0, "FY2025": 110.0},
    "cost_of_goods_sold": {"FY2024": 58.0, "FY2025": 64.0},
    "operating_expenses": {"FY2024": 20.0, "FY2025": 21.0},
    "ebitda": {"FY2024": 22.0, "FY2025": 25.0},
    "taxes": {"FY2024": 3.0, "FY2025": 3.3},
    "net_income": {"FY2024": 10.0, "FY2025": 11.0},
}


def test_missing_required_field():
    values = {k: dict(v) for k, v in BASE.items()}
    del values["taxes"]["FY2025"]
    flags = missing_fields(facts(values))
    assert [f["title"] for f in flags] == ["Income taxes missing for FY2025"]
    assert flags[0]["severity"] == "high"


def test_missing_only_checks_statements_present():
    # no balance sheet uploaded, so no balance sheet items are required
    assert missing_fields(facts(BASE)) == []


def test_gross_profit_tie_out_tolerance():
    values = {**BASE, "gross_profit": {"FY2024": 42.1, "FY2025": 47.0}}  # FY2024 off by 0.1 (0.24%), FY2025 off by 1.0
    flags = gross_profit_tie_out(facts(values))
    assert [f["detail"]["period"] for f in flags] == ["FY2025"]


def test_balance_sheet_tie_out():
    values = {
        "total_assets": {"FY2024": 1000.0, "FY2025": 1000.0},
        "total_liabilities": {"FY2024": 600.0, "FY2025": 600.0},
        "total_equity": {"FY2024": 398.0, "FY2025": 390.0},  # 0.2% (ok) and 1% (flag)
    }
    flags = balance_sheet_tie_out(facts(values, balance=("FY2024", "FY2025")))
    assert len(flags) == 1 and flags[0]["detail"]["difference"] == pytest.approx(10.0)
    assert flags[0]["refs"]  # every flag links to its cells


def test_retained_earnings_roll_forward():
    values = {
        "retained_earnings": {"FY2024": 100.0, "FY2025": 150.0},
        "net_income": {"FY2025": 70.0},  # RE grew 50, income 70: dividends may explain it
    }
    flags = retained_earnings_tie_out(facts(values, balance=("FY2024", "FY2025")))
    assert len(flags) == 1 and flags[0]["severity"] == "medium"


def test_swings_include_margin_title_and_expense_lines(monkeypatch):
    values = {k: dict(v) for k, v in BASE.items()}
    values["revenue"]["FY2025"] = 100.0
    values["cost_of_goods_sold"]["FY2025"] = 69.0  # gross margin 42% -> 31%, COGS +19% (under 20%)
    titles = [f["title"] for f in swings(facts(values))]
    assert "Gross margin fell from 42% to 31% in FY2025" in titles
    assert not any(t.startswith("Cost of goods sold") for t in titles)
    monkeypatch.setenv("FINDASH_SWING_THRESHOLD", "0.10")
    assert any(t.startswith("Cost of goods sold rose 19%") for t in (f["title"] for f in swings(facts(values))))


def test_swing_detail_stores_both_periods():
    values = {k: dict(v) for k, v in BASE.items()}
    values["operating_expenses"]["FY2025"] = 30.0
    flag = next(f for f in swings(facts(values)) if f["detail"]["metric"] == "operating_expenses")
    assert flag["detail"]["prior_value"] == 20.0 and flag["detail"]["value"] == 30.0
    assert flag["detail"]["pct_change"] == pytest.approx(0.5)


def test_quote_check_ignores_case_and_line_breaks():
    page = "Financial highlights\nRevenue grew 25% in\nFY2025 to $11.7 million."
    assert quote_on_page("revenue grew 25% in FY2025 to $11.7 million.", page)
    assert not quote_on_page("Revenue grew 30% in FY2025", page)


def test_offline_claims():
    claims = offline_claims(2, "Revenue grew 25% in FY2025 to $11.7 million. Gross margin was 42% in FY2024. EBITDA of $1.54 million in FY2024.")
    found = {(c["metric"], c["period"], c["claimed_value"], c["unit"]) for c in claims}
    assert found == {("revenue_growth", "FY2025", 25.0, "%"), ("gross_margin", "FY2024", 42.0, "%"), ("ebitda", "FY2024", 1_540_000.0, "$")}
