# feature 6: diligence questions for the seller and a summary memo
# numbers in the memo come from code; the model only writes sentences and must cite a flag for every risk

import json

from app.deals.addbacks.review import addback_summary
from app.deals.audit.events import log, now
from app.deals.health_check.rules import fmt_money, fmt_pct, gross_margin, ebitda_margin, load_facts, previous_period
from app.deals.model_client import NeedsReview, call_json, require, text_of
from app.deals.outputs.pdf import build_pdf
from app.deals.standardization.mapping import template

QUESTION_PROMPT = (
    "You write due diligence questions for a buyer reviewing a company. You get one issue that code found in the "
    "seller's financials. Write one clear, polite question for the seller's management. Use only the facts given. "
    "Return {\"question\": text}."
)
MEMO_PROMPT = (
    "You draft a short diligence memo for a private equity analyst. You get the company name, key metrics that code "
    "already computed, and the open issues (flags) with their ids. Do not compute new numbers; only restate numbers "
    "given to you. Return {\"overview\": 2-3 sentences, \"top_risks\": [{\"text\": one sentence, \"flag_id\": the id "
    "of the flag it comes from}], \"open_questions\": [short questions]}. Every risk must cite a real flag_id."
)


def open_flags(db, deal_id):
    return db.execute(
        "SELECT * FROM flags WHERE deal_id = ? AND status = 'open'"
        " ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id",
        (deal_id,),
    ).fetchall()


def offline_question(item):
    detail = json.loads(item["detail_json"])
    key = item["rule_key"]
    period = detail.get("period", "")
    if key.startswith("missing:"):
        name = template()[detail["item"]]["display"].lower()
        return f"Could you share the {name} figure for {period}, or explain why it is not in the statements?"
    if key.startswith("tie_out:balance"):
        return f"The {period} balance sheet does not balance. Could you send the reconciliation and confirm which line is off?"
    if key.startswith("tie_out:gross_profit"):
        return f"Gross profit for {period} does not equal revenue minus cost of goods sold. Could you walk us through the difference?"
    if key.startswith("tie_out:retained_earnings"):
        return f"Could you explain the movement in retained earnings in {period}, including any dividends or owner distributions?"
    if key.startswith("swing:"):
        return f"We noticed this change: {item['title']}. Could you explain what drove it?"
    if key.startswith("addback:recurring"):
        return f"'{detail['label']}' is added back as a one-time cost in {', '.join(detail['periods'])}. Why should we treat it as non-recurring?"
    if key.startswith("addback:size"):
        return f"Could you provide support (invoices or agreements) for the '{detail['label']}' add-back?"
    if key.startswith("addback:math"):
        return f"Adjusted EBITDA for {period} does not equal reported EBITDA plus the listed add-backs. Could you send the full bridge?"
    if key.startswith("pitch:"):
        return f"The CIM (page {detail['page_number']}) says: \"{detail['quote']}\" The financial statements show a different figure. Which is correct?"
    return f"Could you help us understand this item: {item['title']}?"


def generate_questions(db, deal_id):
    flags = open_flags(db, deal_id)
    db.execute("DELETE FROM questions WHERE deal_id = ?", (deal_id,))
    for item in flags:
        try:
            reply = call_json(
                db, deal_id, "diligence_question", QUESTION_PROMPT,
                {"title": item["title"], "detail": json.loads(item["detail_json"])},
                lambda r: {"question": text_of(r.get("question") if isinstance(r, dict) else None, 500)},
                lambda: {"question": offline_question(item)},
            )
            text = reply["question"]
        except NeedsReview:
            text = offline_question(item) + " (Standard wording: the model reply failed validation.)"
        db.execute("INSERT INTO questions (deal_id, flag_id, text) VALUES (?, ?, ?)", (deal_id, item["id"], text))
    log(db, deal_id, "system", "questions generated", {"count": len(flags)})


def key_metrics(db, deal_id):
    """Headline figures for the latest year, computed in code, each with source cells."""
    facts = load_facts(db, deal_id)
    periods = sorted(facts.values.get("revenue", {}))
    if not periods:
        return [], None
    period = periods[-1]
    prior = previous_period(period, periods)
    metrics = []

    def add(name, text, cells):
        metrics.append({"name": name, "text": text, "cells": cells})

    revenue = facts.get("revenue", period)
    add(f"Revenue {period}", fmt_money(revenue), facts.cells(("revenue", period)))
    if prior and facts.get("revenue", prior):
        growth = revenue / facts.get("revenue", prior) - 1
        add(f"Revenue growth {period}", fmt_pct(growth, 1), facts.cells(("revenue", prior), ("revenue", period)))
    margin, pairs = gross_margin(facts, period)
    if margin is not None:
        add(f"Gross margin {period}", fmt_pct(margin, 1), facts.cells(*pairs))
    if facts.get("ebitda", period) is not None:
        add(f"EBITDA {period}", fmt_money(facts.get("ebitda", period)), facts.cells(("ebitda", period)))
        margin, pairs = ebitda_margin(facts, period)
        if margin is not None:
            add(f"EBITDA margin {period}", fmt_pct(margin, 1), facts.cells(*pairs))
    summary = addback_summary(db, deal_id)
    for total in summary["totals"]:
        if total["period"] == period and total["seller"] and total["analyst"] is not None:
            add(f"Seller's adjusted EBITDA {period}", fmt_money(total["seller"]["value"]), total["seller"]["cells"])
            add(f"Analyst's adjusted EBITDA {period}", fmt_money(total["analyst"]), total["analyst_cells"])
    return metrics, period


def memo_validator(flag_ids):
    def validate(reply):
        require(isinstance(reply, dict), "expected an object")
        overview = text_of(reply.get("overview"), 1200)
        risks = reply.get("top_risks")
        require(isinstance(risks, list), "top_risks must be a list")
        questions = reply.get("open_questions")
        require(isinstance(questions, list), "open_questions must be a list")
        # drop any risk sentence that does not name a real flag
        kept = [
            {"text": risk["text"].strip(), "flag_id": risk["flag_id"]}
            for risk in risks
            if isinstance(risk, dict) and isinstance(risk.get("text"), str) and risk["text"].strip()
            and isinstance(risk.get("flag_id"), int) and risk["flag_id"] in flag_ids
        ]
        return {
            "overview": overview,
            "top_risks": kept,
            "open_questions": [q.strip() for q in questions if isinstance(q, str) and q.strip()][:10],
            "dropped_risks": len(risks) - len(kept),
        }
    return validate


def generate_memo(db, deal_id):
    deal = db.execute("SELECT * FROM deals WHERE id = ?", (deal_id,)).fetchone()
    metrics, period = key_metrics(db, deal_id)
    flags = open_flags(db, deal_id)
    flag_ids = {item["id"] for item in flags}
    questions = [row["text"] for row in db.execute("SELECT text FROM questions WHERE deal_id = ? ORDER BY id", (deal_id,))]

    def offline():
        high = [item for item in flags if item["severity"] == "high"]
        return {
            "overview": (
                f"{deal['company_name']}: FinDash reviewed the seller's financials"
                + (f" through {period}" if period else "")
                + f" and found {len(flags)} open issues, {len(high)} of them high severity."
            ),
            "top_risks": [{"text": item["title"] + ".", "flag_id": item["id"]} for item in flags[:6]],
            "open_questions": questions[:8],
            "dropped_risks": 0,
        }

    try:
        memo = call_json(
            db, deal_id, "summary_memo", MEMO_PROMPT,
            {"company_name": deal["company_name"],
             "key_metrics": [{"name": m["name"], "value": m["text"]} for m in metrics],
             "flags": [{"flag_id": item["id"], "severity": item["severity"], "title": item["title"]} for item in flags]},
            memo_validator(flag_ids), offline,
        )
    except NeedsReview:
        memo = offline()
        memo["overview"] += " (Standard wording: the model reply failed validation.)"
    memo["key_numbers"] = [{"name": m["name"], "text": m["text"]} for m in metrics]
    db.execute(
        "INSERT OR REPLACE INTO memos (deal_id, content_json, created_at) VALUES (?, ?, ?)",
        (deal_id, json.dumps(memo), now()),
    )
    log(db, deal_id, "system", "memo generated", {"risks": len(memo["top_risks"]), "dropped_risks": memo["dropped_risks"]})
    return memo


def memo_markdown(company, memo, flag_titles):
    lines = [f"# Diligence memo: {company}", "", "## Overview", "", memo["overview"], "", "## Key numbers", ""]
    lines += [f"- **{m['name']}:** {m['text']}" for m in memo["key_numbers"]] or ["- No standardized figures yet."]
    lines += ["", "## Top risks", ""]
    lines += [f"- {r['text']} *(flag #{r['flag_id']}: {flag_titles.get(r['flag_id'], '')})*" for r in memo["top_risks"]] or ["- No open flags."]
    lines += ["", "## Open questions", ""]
    lines += [f"{i}. {q}" for i, q in enumerate(memo["open_questions"], 1)] or ["- None."]
    return "\n".join(lines) + "\n"


def memo_pdf(company, memo, flag_titles):
    blocks = [("title", f"Diligence memo: {company}"), ("heading", "Overview"), ("text", memo["overview"]), ("heading", "Key numbers")]
    blocks += [("bullet", f"{m['name']}: {m['text']}") for m in memo["key_numbers"]]
    blocks.append(("heading", "Top risks"))
    blocks += [("bullet", f"{r['text']} (flag #{r['flag_id']})") for r in memo["top_risks"]] or [("text", "No open flags.")]
    blocks.append(("heading", "Open questions"))
    blocks += [("bullet", q) for q in memo["open_questions"]] or [("text", "None.")]
    return build_pdf(blocks)
