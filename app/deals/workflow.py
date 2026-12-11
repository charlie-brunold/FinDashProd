from app.deals.addbacks.review import review_addbacks
from app.deals.health_check.rules import run_health_check
from app.deals.pitch_vs_reality.claims import check_pitch, extract_claims
from app.deals.standardization.mapping import build_standard_values, map_deal
from app.deals.upload.parsers import add_file, classify_sheets, parse_pdf, parse_workbook


def recompute(connection, deal_id):
    """Update the values and checks that use the deal mappings."""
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
