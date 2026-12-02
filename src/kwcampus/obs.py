"""Structured logs and CloudWatch metrics (Embedded Metric Format) without personal data.

Only counters and short status codes are logged. Notice titles, Discord message
content, tokens, and HTTP bodies never go to the logs.
"""

from __future__ import annotations

import contextvars
import json
import time

NAMESPACE = "KwCampus"


def log(event: str, **fields: object) -> None:
    # flush: behind Lambda Web Adapter stdout is a pipe, so unflushed lines sit in the buffer and
    # are lost when the sandbox is frozen or recycled (security events went missing this way).
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, default=str), flush=True)


def metrics(**values: int) -> None:
    print(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {"Namespace": NAMESPACE, "Dimensions": [[]], "Metrics": [{"Name": k} for k in values]}
                    ],
                },
                **values,
            }
        ),
        flush=True,
    )


# Short codes a request adds to its own "http" log line (bridge/requestlog.py): how many rows a search found, why a
# read was refused, what the PC agent answered. Counts and codes only, never what was asked or found.
_NOTES: contextvars.ContextVar[dict | None] = contextvars.ContextVar("kw_notes", default=None)


def note(**codes: object) -> None:
    """Add to the current request's log line; nothing outside a logged request (the public MCP, tests)."""
    notes = _NOTES.get()
    if notes is not None:
        notes.update(codes)


def start_notes() -> tuple[dict, contextvars.Token]:
    notes: dict = {}
    return notes, _NOTES.set(notes)
