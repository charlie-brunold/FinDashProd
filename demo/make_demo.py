# builds the fictional Bean & Barrel Coffee Co. demo deal
# run from the repo root: python demo/make_demo.py
#
# deliberate issues the demo must surface:
#   1. taxes are blank for FY2025 (missing required field)
#   2. the FY2024 balance sheet is off by $40,000 (0.7% of assets)
#   3. gross margin falls from 42% to 31% in FY2025
#   4. a "one-time legal settlement" add-back appears in all three years
#   5. "Occupancy & other charges" maps to operating expenses with low confidence
#   6. the CIM says revenue grew 25% in FY2025; the workbook shows 17%

import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from app.deals.outputs.pdf import build_pdf  # noqa: E402

YEARS = ("FY2023", "FY2024", "FY2025")

INCOME = [
    ("Net sales", 8_550_000, 10_000_000, 11_700_000),
    ("Cost of sales", 5_001_750, 5_800_000, 8_073_000),
    ("Gross profit", 3_548_250, 4_200_000, 3_627_000),
    ("Store opex", 1_880_000, 2_200_000, 2_450_000),
    ("Occupancy & other charges", 400_000, 460_000, 520_000),
    ("EBITDA", 1_268_250, 1_540_000, 657_000),
    ("Depreciation", 310_000, 340_000, 365_000),
    ("Interest on bank loan", 95_000, 102_000, 110_000),
    ("Income tax", 224_400, 263_500, None),
    ("Net income", 638_850, 834_500, 136_500),
]

BALANCE = [
    ("Cash at bank", 620_000, 980_000, 860_000),
    ("Receivables", 140_000, 160_000, 175_000),
    ("Inventory", 310_000, 345_000, 420_000),
    ("Total current assets", 1_070_000, 1_485_000, 1_455_000),
    ("Property & equipment, net", 3_640_000, 4_029_500, 4_136_000),
    ("Total assets", 4_710_000, 5_514_500, 5_591_000),
    ("Trade payables", 610_000, 690_000, 820_000),
    ("Total current liabilities", 610_000, 690_000, 820_000),
    ("Bank loan", 1_500_000, 1_350_000, 1_200_000),
    ("Total liabilities", 2_110_000, 2_040_000, 2_020_000),
    ("Share capital", 500_000, 500_000, 500_000),
    ("Retained earnings", 2_100_000, 2_934_500, 3_071_000),
    ("Total equity", 2_600_000, 3_434_500, 3_571_000),
]

ADJUSTMENTS = [
    ("Reported EBITDA", 1_268_250, 1_540_000, 657_000),
    ("One-time legal settlement", 85_000, 90_000, 95_000),
    ("Store pre-opening costs (new Dallas store)", None, 45_000, None),
    ("Owner's family member salary", None, None, 60_000),
    ("Adjusted EBITDA", 1_353_250, 1_675_000, 812_000),
]


def write_sheet(workbook, name, title, rows):
    sheet = workbook.create_sheet(name)
    sheet.append([title])
    sheet["A1"].font = Font(bold=True, size=13)
    sheet.append(["USD"])
    sheet.append(["", *YEARS])
    for cell in sheet[3]:
        cell.font = Font(bold=True)
    for label, *values in rows:
        sheet.append([label, *values])
    for row in sheet.iter_rows(min_row=4, min_col=2):
        for cell in row:
            cell.number_format = "#,##0"
    sheet.column_dimensions["A"].width = 44
    for column in "BCD":
        sheet.column_dimensions[column].width = 14


def check_numbers():
    income = {label: values for label, *values in INCOME}
    for i in range(3):
        sales, cost = income["Net sales"][i], income["Cost of sales"][i]
        assert income["Gross profit"][i] == sales - cost
        assert income["EBITDA"][i] == income["Gross profit"][i] - income["Store opex"][i] - income["Occupancy & other charges"][i]
    balance = {label: values for label, *values in BALANCE}
    for i in range(3):
        gap = balance["Total assets"][i] - balance["Total liabilities"][i] - balance["Total equity"][i]
        assert gap == (40_000 if i == 1 else 0), gap
    adjustments = {label: values for label, *values in ADJUSTMENTS}
    for i in range(3):
        added = sum(v[i] or 0 for label, *v in ADJUSTMENTS[1:-1])
        assert adjustments["Adjusted EBITDA"][i] == adjustments["Reported EBITDA"][i] + added


CIM_PAGES = [
    [
        ("title", "Bean & Barrel Coffee Co."),
        ("heading", "Confidential Information Memorandum"),
        ("text", "Prepared for prospective buyers. December 2025."),
        ("text", "Bean & Barrel Coffee Co. is a regional coffee chain with 14 cafes across Texas and Oklahoma. "
                 "The company roasts its own beans and sells drinks, pastries and packaged coffee."),
        ("text", "The founders are seeking a partner to fund the next stage of growth."),
    ],
    [
        ("title", "Financial highlights"),
        ("text", "Revenue grew 25% in FY2025 to $11.7 million, driven by new cafes and a loyalty program."),
        ("text", "Gross margin was 42% in FY2024, reflecting our direct relationships with coffee farms."),
        ("text", "The business generated EBITDA of $1.54 million in FY2024."),
        ("text", "Management believes the company is well placed for continued expansion."),
    ],
    [
        ("title", "Growth plan"),
        ("text", "Bean & Barrel plans to open four new cafes in Dallas and Tulsa and expand wholesale accounts with grocery chains."),
        ("text", "A new roastery will add capacity for the next five years."),
    ],
]


def build_cim():
    # one pdf page per section: build each page separately, then join them
    from io import BytesIO

    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for blocks in CIM_PAGES:
        writer.add_page(PdfReader(BytesIO(build_pdf(blocks))).pages[0])
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def main():
    check_numbers()
    workbook = Workbook()
    workbook.remove(workbook.active)
    write_sheet(workbook, "P&L Summary", "Bean & Barrel Coffee Co. - Profit and loss", INCOME)
    write_sheet(workbook, "Balance Sheet", "Bean & Barrel Coffee Co. - Balance sheet at year end", BALANCE)
    write_sheet(workbook, "EBITDA Bridge", "Bean & Barrel Coffee Co. - EBITDA adjustments (seller)", ADJUSTMENTS)
    workbook.save(HERE / "bean_and_barrel_financials.xlsx")
    (HERE / "bean_and_barrel_cim.pdf").write_bytes(build_cim())
    print("wrote demo/bean_and_barrel_financials.xlsx and demo/bean_and_barrel_cim.pdf")


if __name__ == "__main__":
    main()
