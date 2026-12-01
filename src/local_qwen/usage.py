"""Backend token receipts and daily counters in one authenticated user's workspace."""
import asyncio
import json
from datetime import date

from .sse import EventData


def token_usage(value):
    """Accept complete, consistent backend counters. Extra provider details are optional."""
    if not isinstance(value, dict):
        return None
    keys = ("prompt_tokens","completion_tokens","total_tokens")
    counts = [value.get(key) for key in keys]
    if any(type(n) is not int or not 0 <= n <= 2**31-1 for n in counts):
        return None
    if counts[0] + counts[1] != counts[2]:
        return None
    return dict(zip(keys, counts))


def record_completion(db, day, model, source, usage):
    db.execute("""INSERT INTO daily_usage(day,model,source,requests,reported_requests,prompt_tokens,completion_tokens)
                  VALUES(?,?,?,1,?,?,?)
                  ON CONFLICT(day,model,source) DO UPDATE SET requests=requests+1,
                      reported_requests=reported_requests+excluded.reported_requests,
                      prompt_tokens=prompt_tokens+excluded.prompt_tokens,
                      completion_tokens=completion_tokens+excluded.completion_tokens""",
               (day,model,source,int(usage is not None),
                usage["prompt_tokens"] if usage else 0, usage["completion_tokens"] if usage else 0))


def usage_period(through: date, days: int):
    if not 1 <= days <= 365:
        raise ValueError("天数须在 1 到 365 之间")
    start = date.fromordinal(max(1, through.toordinal() - days + 1))
    return {"from_date": start.isoformat(), "through_date": through.isoformat(), "timezone": "UTC"}


def empty_totals():
    return dict.fromkeys(("requests", "reported_requests", "prompt_tokens", "completion_tokens", "total_tokens"), 0)


def add_counts(totals, item):
    for key in totals:
        totals[key] += item[key]


def usage_report(db, through: date, days: int):
    period = usage_period(through, days)
    totals = empty_totals()
    models = []
    for row in db.execute("""SELECT model,source,SUM(requests) AS requests,
                             SUM(reported_requests) AS reported_requests,SUM(prompt_tokens) AS prompt_tokens,
                             SUM(completion_tokens) AS completion_tokens,
                             MIN(typeof(requests) = 'integer' AND requests >= 0
                                 AND typeof(reported_requests) = 'integer' AND reported_requests BETWEEN 0 AND requests
                                 AND typeof(prompt_tokens) = 'integer' AND prompt_tokens >= 0
                                 AND typeof(completion_tokens) = 'integer' AND completion_tokens >= 0
                                 AND (reported_requests > 0 OR (prompt_tokens = 0 AND completion_tokens = 0))
                                 AND typeof(model) = 'text' AND length(model) > 0
                                 AND source IN ('api', 'workspace')) AS valid
                             FROM daily_usage
                             WHERE day BETWEEN ? AND ? GROUP BY model,source ORDER BY model,source""",
                          (period["from_date"], period["through_date"])):
        item = dict(row)
        if item.pop("valid") != 1:
            raise ValueError("用量账本包含无效计数")
        item["total_tokens"] = item["prompt_tokens"] + item["completion_tokens"]
        add_counts(totals, item)
        models.append(item)
    return {**period, "totals": totals, "by_model": models}


def record_json_response(data, record):
    try:
        event = json.loads(data)
    except (ValueError, RecursionError):
        return
    if not isinstance(event, dict) or "error" in event:
        return
    choices = event.get("choices")
    if isinstance(choices, list) and any(isinstance(c, dict) and isinstance(c.get("message"), dict) for c in choices):
        record(token_usage(event.get("usage")))


async def observe_api_stream(upstream, record):
    # Forward every byte. Inspect one SSE event at a time without accumulating the response.
    events = EventData()
    finished = failed = done = False
    usage = None
    async for chunk in upstream.aiter_bytes():
        if not done:
            for data in events.feed(chunk):
                if data == b"[DONE]":
                    done = True
                    if finished and not failed:
                        await asyncio.to_thread(record, usage)
                    break
                try:
                    event = json.loads(data)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                if "error" in event:
                    failed = True
                choices = event.get("choices")
                if isinstance(choices, list) and any(isinstance(c, dict) and c.get("finish_reason") for c in choices):
                    finished = True
                if finished and event.get("usage") is not None:
                    usage = token_usage(event["usage"])
        yield chunk
