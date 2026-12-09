# FinDash

FinDash reviews quarterly statements from Excel or CSV files. The review starts when you choose or drop your files.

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

## Review a workbook

1. Choose or drop your Excel or CSV files.
2. If you expected more quarters or use a different conflict threshold, change **Review settings**.
3. Ask a question in **Ask workbook**.
4. Open a finding to see its source cells or CSV lines.
5. Use **Source figures** to check one quarter at a time.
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
| `OPENAI_API_KEY` | Draft client questions from issue labels and quarters. FinDash adds amounts and citations locally. |
| `GROQ_API_KEY` | Word an answer from the question and the selected workbook evidence. |
| `GROQ_MODEL` | Select a different Groq model. The default comes from Prototype 3. |

Gunicorn serves the Flask application from `main:app`.
