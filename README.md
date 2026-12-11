# FinDash

FinDash reviews quarterly statements from Excel or CSV files. The review starts when you choose or drop your files.

## Demo walkthrough

1. Download the Harbor Toolworks workbook from **Download sample workbook**, then upload it with **Choose files**. The audit checks 28 expected quarters and finds three conflicts, two missing quarters, and two missing line items.
2. Open the **2025-Q2 Revenue** finding. The income statement reports $1,245,000 and the management summary reports $1,254,000. Choose **View source rows** to see the two workbook cells and their standardized account.
3. Select **Standardized figures** and open **Account mappings** to show the original labels, recognized accounts, and number of rows. The CSV export includes source references.
4. Return to the finding and select **Ask about this finding**, then **Send**. Expand the answer sources and select `Management Summary!I6` to highlight that row. For an example that uses commentary, ask “What drove 2025-Q3 revenue growth?”
5. In **Client request**, select **Create draft**. Edit the draft and use **Copy draft** or **Download draft**.

The walkthrough works without API keys. **Choose files** also accepts your own quarterly Excel or CSV files.

## Run locally

1. Install the dependencies.
   ```sh
   python -m pip install -r requirements.txt
   ```
2. Start Flask.
   ```sh
   python -m flask --app main run
   ```
3. Open the local dashboard. [FinDash](http://127.0.0.1:5000)

On macOS, AirPlay Receiver uses port 5000. If the page does not load, run `python -m flask --app main run --port 5050` and open http://127.0.0.1:5050.

## Repository layout

```text
main.py                         Flask and Gunicorn entry point
app/
  deals/
    upload/                     Excel and PDF parsers and sheet classification
    standardization/            Account mappings and the standard template
    health_check/               Financial checks and flags
    addbacks/                   EBITDA add-back checks and totals
    pitch_vs_reality/           Claims from the pitch deck and workbook comparisons
    outputs/                    Questions, memos, and PDF export
    audit/                      Audit log records
    templates/deals/tabs/       One template per deal tab
  quarterly_review/             Workbook audit, figures, assistant, and client request
  static/                       Stylesheets, JavaScript, and fonts
demo/                           Deal demo files and generator
tests/                          Deal workspace and quarterly review tests
```

`app/deals/routes.py` handles deal requests. `app/deals/workflow.py` runs the checks after an upload or a mapping change.

## Review a workbook

1. Choose or drop your Excel or CSV files.
2. If you expected more quarters or use a different conflict threshold, change **Review settings**.
3. Open a finding to see its source cells or CSV lines.
4. Use **Standardized figures** to check one quarter at a time, inspect original statement rows, and export the normalized rows.
5. Ask a question in **Ask workbook** and follow figure citations back to the original rows.
6. Use **Client request** to create a draft from the findings.
7. Edit the draft before you copy or download it.

Use quarterly figures for one company in comparable US dollars. The default conflict tolerance is one dollar.

| File | Layout |
| --- | --- |
| Excel | Use an **Income Statement** sheet. You can also include **Management Summary** and **Management Notes** sheets. |
| CSV | Use the columns `period,line_item,amount` and periods such as `2025-Q2`. |

The Excel statement sheets accept the same three columns as CSV. They also accept `Quarter, Line item, 2019, 2020, ...`.
For notes, use `period,line_item,topic,commentary` in the **Management Notes** sheet.

## How the review works

- The audit cleans line item labels and matches known aliases. It puts unclear labels in the input review and shows a word similarity suggestion when one is available.
- The audit compares the lowest and highest reported amounts for each quarter and line item. A difference must be greater than the tolerance to count as a conflict.
- The figures table uses the ledger rows from that audit. It calculates gross margin from revenue and cost of goods sold when both figures are available.
- The assistant finds matching figures and notes in the same workbook. Python calculates changes and differences before the assistant writes an answer.
- The browser keeps the selected files during the review and sends them with each action. Flask removes the temporary copies after each audit.

The figures table uses the standardization demo’s quarterly view and gross margin formula. The same four income statement accounts drive the audit and the assistant. [FinDash prototypes](https://github.com/charlie-brunold/FinDash)

## Model access on Railway

The audit, the evidence view, and the local follow-up draft work without API keys. Set these variables on the Railway service to enable the model buttons.

| Variable | Use |
| --- | --- |
| `OPENAI_API_KEY` | Draft client questions and answer questions in Deal Insights. |
| `GROQ_API_KEY` | Word an answer from the question and the selected workbook evidence. |
| `GROQ_MODEL` | Select a different Groq model. The default comes from Prototype 3. |

Gunicorn serves the Flask application from `main:app`.


## Deal workspace

The **Deal workspace** at `/deals` reviews a private equity target. Upload Excel financials and an optional pitch deck (CIM) as a PDF.

1. **Upload** reads every cell and detects each sheet's statement type. Change a type from its dropdown.
2. **Standardized** maps the seller's row labels to `app/deals/standardization/standard_template.json`. Mappings below 80% confidence need approval. FinDash uses approved mappings on later deals.
3. **Health Check** uses the rules in `app/deals/health_check/rules.py`. The rules check for missing fields, tie-out differences, and year-over-year changes above 20%. Set `FINDASH_SWING_THRESHOLD` to change the limit.
4. **Add-backs** checks the seller's EBITDA adjustments for recurring "one-time" costs, large items and bridge math. Accept or reject each add-back to get the analyst's adjusted EBITDA.
5. **Pitch vs Reality** compares claims quoted from the CIM with the same figures computed from the workbook. A claim is discarded if its quote is not on its page.
6. **Deal Insights** answers questions about the deal and suggests next steps with sources.
7. **Outputs** drafts one question per open flag and a memo. Download the memo as Markdown or PDF.
8. **Audit** lists every upload, mapping, approval, edit, and model call.

Every number, flag and quote opens the original cell or PDF page in a side panel.

Select **Load demo deal** for Bean & Barrel Coffee Co., a fictional coffee chain with six planted issues. To rebuild the demo files, run `python demo/make_demo.py`.

### Cairnwell Microdevices class demo

Cairnwell is a fictional chip manufacturer that seeks a majority investor. Shipments increased in FY2025 while wafer yield and gross margin decreased.

Select **Load Cairnwell demo** on the **Deals** page. For a manual upload, use the [Excel workbook](demo/cairnwell_financials.xlsx) and [seller PDF](demo/cairnwell_seller_cim.pdf).

The Cairnwell preset uses built-in rules for the walkthrough. Deal Insights uses OpenAI if the server has a key.

1. In **Standardized**, approve *Fab overhead and support* as operating expenses. The FY2025 total changes from $30.0 million to $35.6 million.
2. In **Health Check**, open the FY2025 revenue conflict. The income statement shows $176 million and the management report shows $188 million.
3. Open the FY2025 retained earnings flag. Check the $3 million dividend on the workbook's **Cash Flow** sheet before you assess the flag.
4. In **Add-backs**, reject *One-time yield recovery costs*. The cost appears in all four years. FY2025 analyst adjusted EBITDA decreases from $24.38 million to $19.18 million.
5. In **Pitch vs Reality**, open page 2 of the seller PDF. Compare the 24% revenue growth claim with the workbook's 15.8%. The seller's FY2026 forecast has no workbook comparison.
6. In **Outputs**, generate questions and a memo. Download the memo as a PDF.

### Deal Insights

Open **Deal Insights** and select **Prioritize follow-ups** or **Chart revenue**. Select **Ask about this deal**.
Select a source in the answer or chart to inspect the evidence.

Deal Insights uses the same server key and Chat Completions client as the quarterly review.
The prompt uses a system role, delimited deal evidence, and examples of JSON answers with and without a chart.
When the model selects chart metrics and periods, FinDash uses the values and source links from the deal.

With `GROQ_API_KEY` set, Groq classifies sheets, suggests mappings, labels add-backs, finds CIM claims, and writes questions and memos.
FinDash computes the figures and checks the JSON reply. If the reply fails, FinDash tries once more before it flags the reply for review.
Without a Groq key, built-in rules do those jobs.

Deal data is stored in SQLite at `instance/findash.db`. Set `FINDASH_DB` to use another path. On Railway, attach a volume or the data resets on each deploy.

### Tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest
```
