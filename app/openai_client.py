import os

FRONTIER_MODEL = "gpt-5.2"


def configured_api_key():
    return os.environ.get("OPENAI_API_KEY", "").strip()


def chat_json(messages, model, api_key=None, **options):
    from openai import OpenAI

    key = (api_key or configured_api_key()).strip()
    if not key:
        raise ValueError("Set the OpenAI API key on the server.")
    with OpenAI(api_key=key, timeout=20, max_retries=0) as client:
        return client.chat.completions.create(
            model=model,
            messages=messages,
            response_format={"type": "json_object"},
            store=False,
            **options,
        )
