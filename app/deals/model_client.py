# strict json calls to groq for the deal workspace
# the model only classifies, matches, quotes and writes prose; code checks every answer
# Use built-in rules when Groq is not enabled for the deal.

import hashlib
import json
import os

from app.deals.audit.events import log
from app.groq import DEFAULT_MODEL, GROQ_BASE_URL

OFFLINE_MODEL = "offline-rules"


class NeedsReview(Exception):
    """The model answered twice without matching the schema."""


def model_name():
    return os.environ.get("GROQ_MODEL", DEFAULT_MODEL)


def api_key():
    key = os.environ.get("GROQ_API_KEY", "").strip()
    return key if key and not key.startswith("your_") else ""


def groq_enabled(db, deal_id):
    if not api_key():
        return False
    demo = db.execute(
        "SELECT payload_json FROM audit_log WHERE deal_id = ? AND action = 'demo deal loaded' LIMIT 1",
        (deal_id,),
    ).fetchone()
    return not (demo and json.loads(demo["payload_json"]).get("built_in_rules"))


def _client():
    # import here so the offline path never needs network settings
    from openai import OpenAI

    return OpenAI(api_key=api_key(), base_url=GROQ_BASE_URL, timeout=30, max_retries=0)


def _ask_model(system, payload):
    with _client() as client:
        response = client.chat.completions.create(
            model=model_name(),
            messages=[
                {"role": "system", "content": system + " Reply with one JSON object only."},
                {"role": "user", "content": json.dumps(payload)},
            ],
            response_format={"type": "json_object"},
            temperature=0,
        )
    if not response.choices or not response.choices[0].message.content:
        raise ValueError("empty reply")
    return json.loads(response.choices[0].message.content)


# test hook: tests replace this to return canned replies without a network call
ask_model = _ask_model


def call_json(db, deal_id, prompt_name, system, payload, validate, fallback):
    """Return validate(reply) from the model, or fallback() when the deal uses built-in rules.

    validate raises ValueError on a reply that does not match the schema.
    A bad reply is retried once; a second bad reply raises NeedsReview.
    """
    input_hash = hashlib.sha256(
        json.dumps([prompt_name, system, payload], sort_keys=True).encode()
    ).hexdigest()[:16]

    if not groq_enabled(db, deal_id):
        result = fallback()
        log(db, deal_id, "system", "llm call", {
            "prompt": prompt_name, "model": OFFLINE_MODEL,
            "input_hash": input_hash, "output": result,
        })
        return result

    errors = []
    for attempt in (1, 2):
        try:
            reply = ask_model(system, payload)
            result = validate(reply)
        except Exception as error:  # network, json and schema errors all count as a failed attempt
            errors.append(f"attempt {attempt}: {type(error).__name__}: {str(error)[:200]}")
            continue
        log(db, deal_id, "llm", "llm call", {
            "prompt": prompt_name, "model": model_name(),
            "input_hash": input_hash, "output": result, "attempts": attempt,
        })
        return result

    log(db, deal_id, "llm", "llm call failed", {
        "prompt": prompt_name, "model": model_name(),
        "input_hash": input_hash, "errors": errors, "output": "needs review",
    })
    raise NeedsReview(prompt_name)


# small schema helpers shared by the feature modules

def require(condition, message):
    if not condition:
        raise ValueError(message)


def confidence_of(value):
    require(isinstance(value, (int, float)) and not isinstance(value, bool), "confidence must be a number")
    require(0 <= value <= 1, "confidence must be between 0 and 1")
    return float(value)


def text_of(value, limit=600):
    require(isinstance(value, str) and value.strip(), "expected text")
    return value.strip()[:limit]
