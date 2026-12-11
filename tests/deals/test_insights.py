import json
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import openai

from app.deals import insights, storage
from app.openai_client import FRONTIER_MODEL


def demo_url(client):
    return urlsplit(client.post("/deals/demo").location).path


def test_chart_uses_current_deal_data_and_the_shared_openai_key(client, db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    url = demo_url(client)
    other_deal = storage.create_deal(db, "Another company")
    db.execute(
        "INSERT INTO standard_values (deal_id, standard_line_item, period, value, source_cell_ids)"
        " VALUES (?, 'revenue', 'FY2025', 99, '[]')",
        (other_deal,),
    )
    db.commit()
    assert b'id="tab-insights"' in client.get(url).data
    requests = []

    def reply(**payload):
        requests.append(payload)
        answer = {
            "answer": "Revenue rose. <b>Check the workbook.</b>",
            "source_ids": ["revenue:FY2025"],
            "actions": [{"text": "Ask what drove the increase.", "source_ids": ["revenue_growth:FY2025"]}],
            "chart": {"metrics": ["revenue"], "periods": ["FY2024", "FY2025"], "values": [50, 99]},
        }
        message = SimpleNamespace(content=json.dumps(answer))
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=message)])

    @contextmanager
    def fake_client(*, api_key, **options):
        assert api_key == "test-openai-key"
        yield SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=reply)))

    monkeypatch.setattr(openai, "OpenAI", fake_client)
    response = client.post(f"{url}/insights", json={"question": "Chart revenue from FY2024 to FY2025."})
    assert response.status_code == 200
    payload, = requests
    assert payload["model"] == FRONTIER_MODEL
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["store"] is False
    system, user = payload["messages"]
    assert system["role"] == "system" and user["role"] == "user"
    assert "Another company" not in user["content"]
    assert "<deal_data>" in user["content"] and "11700000.0" in user["content"]
    html = response.get_data(as_text=True)
    assert "Revenue by period" in html and "$11,700,000" in html
    assert "$99" not in html and "FY2023" not in html
    assert "data-refs=" in html and "Year-over-year revenue growth, FY2025" in html
    assert "&lt;b&gt;Check the workbook.&lt;/b&gt;" in html
    entry = db.execute("SELECT payload_json FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    assert json.loads(entry["payload_json"]) == {"prompt": "deal_insights", "model": FRONTIER_MODEL}


def test_answer_keeps_next_steps_when_chart_has_unknown_metrics(client, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    url = demo_url(client)
    answer = {
        "answer": "Check the cause of the change.",
        "source_ids": ["revenue:FY2025"],
        "actions": [{"text": "Ask about pricing and volume.", "source_ids": ["revenue:FY2025"]}],
        "chart": None,
    }
    monkeypatch.setattr("app.deals.routes.ask_insights", lambda *_: answer)
    response = client.post(f"{url}/insights", json={"question": "What should I ask about revenue?"})
    assert response.status_code == 200 and b"Next steps" in response.data
    assert b"<figure" not in response.data and b"could not match the chart" not in response.data

    answer["chart"] = {"metrics": ["made_up"], "periods": []}
    response = client.post(f"{url}/insights", json={"question": "Chart revenue."})
    assert response.status_code == 200 and b"Next steps" in response.data
    assert b"<figure" not in response.data and b"could not match the chart" in response.data

    answer["source_ids"] = ["revenue:FY1900"]
    response = client.post(f"{url}/insights", json={"question": "Chart revenue."})
    assert response.status_code == 502
    assert "could not verify" in response.json["error"]


def test_request_checks_deal_question_and_key_before_model_call(client, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    url = demo_url(client)

    def unexpected(*args):
        raise AssertionError("FinDash called OpenAI before it verified the request.")

    monkeypatch.setattr("app.deals.routes.ask_insights", unexpected)
    assert b"Set <code>OPENAI_API_KEY</code>" in client.get(url).data
    assert client.post(f"{url}/insights", json={"question": "   "}).status_code == 400
    assert client.post(f"{url}/insights", json={"question": "a" * (insights.MAX_QUESTION_LENGTH + 1)}).status_code == 400
    assert client.post(f"{url}/insights", json={"question": "Chart revenue."}).status_code == 503
    assert client.post("/deals/999/insights", json={"question": "Chart revenue."}).status_code == 404


def test_chart_uses_a_zero_baseline_and_leaves_missing_periods_out():
    evidence = {
        "periods": ["FY2023", "FY2024", "FY2025"],
        "figures": {"ebitda": {"label": "EBITDA", "unit": "USD", "values": {"FY2023": -100, "FY2025": 300}}},
    }
    chart = insights.chart_from_spec({"metrics": ["ebitda"], "periods": []}, evidence)
    assert chart["zero"] == 25
    assert [(p["period"], p["left"], p["width"]) for p in chart["points"]] == [
        ("FY2023", 0, 25), ("FY2025", 25, 75),
    ]
