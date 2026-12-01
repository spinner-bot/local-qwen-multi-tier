"""Recognize vLLM input-window errors and keep the newest complete history pairs."""
import json


def exceeded(data: bytes) -> bool:
    try:
        body = json.loads(data)
    except (ValueError, UnicodeError):
        return False
    if not isinstance(body, dict):
        return False
    error = body.get("error", body)
    if not isinstance(error, dict):
        return False
    message = str(error.get("message", "")).lower()
    return (error.get("code") == "context_length_exceeded"
            or message.startswith("this model's maximum context length")
            or ("prompt (length " in message and "longer than the maximum model length" in message))


def discard_old_pairs(messages: list[dict]) -> int:
    history = messages[1:-1]
    if not history or len(history) % 2:
        return 0
    if any(row["role"] != ("assistant" if i % 2 else "user") for i, row in enumerate(history)):
        return 0
    pairs = (len(history) // 2 + 1) // 2
    del messages[1:1 + pairs * 2]
    return pairs
