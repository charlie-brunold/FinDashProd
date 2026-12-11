import json
import os

FRONTIER_MODEL = "gpt-5.2"


# class 11 demo 11 1 and 11 1 1 openai client and chat completions messages
# class 11 demo 11 1 2 c and 11 6 prompt for json and draft a professional email from supplied facts
# findash adds an issue specific request format validation and local source citations

# these templates let the demo draft a follow up locally
QUESTIONS = {
    "Missing period": "Could you send the quarterly income statement covering the requested line items?",
    "Missing item": "Could you provide the missing amount for the requested line item?",
    "Conflict": "Could you confirm which reported amount is correct and explain the difference?",
}


def generate_wording(issues, model, api_key=None):
    # import the client only when the optional api feature is used
    try:
        from openai import APIConnectionError, APITimeoutError, OpenAI, OpenAIError
    except ImportError as error:
        raise RuntimeError(
            "Install the packages in requirements.txt to enable model wording."
        ) from error

    api_key = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("Set the OpenAI API key on the server.")
    # send the model issue labels and dates add the raw figures and citations locally
    summaries = [
        {field: issue[field] for field in ("ID", "Type", "Period", "Line items")}
        for issue in issues
    ]
    prompt = (
        "You help a finance team draft client follow-ups. Write one short, polite question per issue. "
        "For missing data, ask the client to provide it. For conflicts, ask which figure is correct "
        "and what caused the difference. Use only the facts provided. The evidence will be attached separately. "
        'Return a JSON object with a "requests" list. Each list entry must contain "id" and "question". '
        "Copy each issue ID exactly.\n\n"
        f"Issues:\n{json.dumps(summaries)}"
    )
    messages = [{"role": "user", "content": prompt}]
    try:
        # return control to the analyst if the model cannot respond promptly
        with OpenAI(api_key=api_key, timeout=20, max_retries=0) as client:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                store=False,
            )
    except APITimeoutError as error:
        raise RuntimeError("OpenAI took too long to respond.") from error
    except APIConnectionError as error:
        raise RuntimeError("FinDash could not reach OpenAI.") from error
    except OpenAIError as error:
        # show a useful error without exposing provider details or credentials
        messages = {
            400: "OpenAI could not process the request.",
            401: "OpenAI rejected the API key. Check the key in Railway.",
            403: "The OpenAI key does not have access to the selected model.",
            404: "OpenAI could not find the selected model.",
            429: "OpenAI reached a usage limit. Check the project quota and billing.",
        }
        raise RuntimeError(
            messages.get(
                getattr(error, "status_code", None),
                "OpenAI could not prepare the draft.",
            )
        ) from error
    if not response.choices:
        raise ValueError("The API did not return a complete draft.")
    choice = response.choices[0]
    if choice.finish_reason != "stop" or not choice.message.content:
        raise ValueError("The API did not return a complete draft.")

    # only use the model draft when it gives one usable question per issue
    try:
        result = json.loads(choice.message.content)
    except json.JSONDecodeError as error:
        raise ValueError("OpenAI returned a draft FinDash could not read.") from error
    suggestions = result.get("requests") if isinstance(result, dict) else None
    ids = {issue["ID"] for issue in summaries}
    if not isinstance(suggestions, list) or len(suggestions) != len(ids):
        raise ValueError("The API draft must provide exactly one request per issue.")
    wording = {}
    for entry in suggestions:
        if not isinstance(entry, dict):
            raise ValueError("Each request must contain an issue ID and a question.")
        issue_id, question = entry.get("id"), entry.get("question")
        if not isinstance(issue_id, str) or issue_id not in ids or issue_id in wording:
            raise ValueError("The API draft must use each issue ID exactly once.")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("Each issue needs a nonempty question.")
        wording[issue_id] = question.strip()
    return wording


def draft_follow_up(issues, use_model=False, model=FRONTIER_MODEL, api_key=None):
    if not issues:
        return (
            "No client follow-up for the configured coverage and reconciliation checks."
        )
    wording = (
        generate_wording(issues, model, api_key=api_key)
        if use_model
        else {issue["ID"]: QUESTIONS[issue["Type"]] for issue in issues}
    )
    lines = [
        "Subject: Follow-up on quarterly income statements",
        "",
        "Hi Finance Team,",
        "",
        "Could you help us close the following items from our income statement review?",
        "",
    ]
    for issue in issues:
        lines.extend(
            [
                f"- {issue['Period']} · {issue['Line items']}",
                f"  {wording[issue['ID']]}",
                f"  Review detail: {issue['Evidence']}",
                "",
            ]
        )
    return "\n".join(lines + ["Thank you,"])
