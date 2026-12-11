from collections import defaultdict

import pandas as pd

from app.quarterly_review.audit import REQUIRED_ITEMS


# use the filename and source cell from the audit without reading the numbers again
def split_source(source, include_filename=False):
    filename, separator, reference = source.rpartition(" · ")
    if separator and "!" in reference:
        return (
            "Management Summary"
            if reference.startswith("Management Summary!")
            else "Ledger"
        ), (f"{filename} · {reference}" if include_filename else reference)
    name, _, line = source.rpartition(", line ")
    return "Ledger", f"{name}!line {line}"


# compare the standard accounts side by side with one row per quarter
def quarterly_figures(audit):
    grouped = defaultdict(list)
    source_rows = defaultdict(list)
    for row in audit.source_rows.to_dict("records"):
        source, reference = split_source(row["Source"], len(audit.files) > 1)
        has_amount = pd.notna(row["USD"])
        source_rows[row["Period"]].append({
            "account": row["Line item"],
            "label": row["Original label"],
            "amount": row["USD"] if has_amount else None,
            "reference": reference,
        })
        if source == "Ledger" and has_amount:
            grouped[row["Period"], row["Line item"]].append((row["USD"], reference))

    quarters = []
    for period in audit.periods:
        figures = []
        for item in REQUIRED_ITEMS:
            rows = grouped[period, item]
            values = {amount for amount, _ in rows}
            # show an amount only when the ledger has one distinct value for the account
            amount = next(iter(values)) if len(values) == 1 else None
            figures.append(
                {
                    "amount": amount,
                    "references": [ref for _, ref in rows],
                    "ambiguous": len(values) > 1,
                }
            )

        # use the standardization demo formula for gross margin and keep missing inputs blank
        revenue, cost = figures[0]["amount"], figures[1]["amount"]
        margin = (
            100 * (revenue - cost) / revenue if revenue and cost is not None else None
        )
        quarters.append({
            "period": period, "figures": figures, "margin": margin, "rows": source_rows[period],
        })
    return quarters
