"""Validation for original, synthetic exam-import files (schema v1)."""
import json
import re

LIMIT = 256_000
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}\Z", re.ASCII)

def invalid_constant(value):
    raise ValueError("Non-standard JSON constant")

def validate(raw):
    """Return a bounded, deterministic report. Do not echo uploaded values."""
    if len(raw) > LIMIT:
        return {"count": 0, "errors": [{"item": 0, "code": "FILE_TOO_LARGE"}]}
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        return {"count": 0, "errors": [{"item": 0, "code": "INVALID_JSON"}]}
    rows = doc.get("questions") if isinstance(doc, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        return {"count": 0, "errors": [{"item": 0, "code": "QUESTIONS_EXPECTED"}]}
    errors, seen = [], set()
    def add(index, code):
        errors.append({"item": index, "code": code})
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            add(index, "QUESTION_OBJECT_EXPECTED")
            continue
        qid = row.get("id")
        if not isinstance(qid, str) or not IDENTIFIER.fullmatch(qid):
            add(index, "INVALID_ID")
        elif qid in seen:
            add(index, "DUPLICATE_ID")
        else:
            seen.add(qid)
        prompt = row.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            add(index, "PROMPT_REQUIRED")
        choices = row.get("choices")
        ok = (isinstance(choices, list) and 2 <= len(choices) <= 6
              and all(isinstance(c, str) and c.strip() for c in choices))
        if not ok:
            add(index, "INVALID_CHOICES")
        answer = row.get("answer")
        if answer is None:
            add(index, "ANSWER_REQUIRED")
        elif type(answer) is not int or answer < 1 or (ok and answer > len(choices)):
            add(index, "ANSWER_OUT_OF_RANGE")
    return {"count": len(rows), "errors": errors}

