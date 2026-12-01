"""Lambda: D-day reminders under announced notices, weekdays 08:30 KST.

A notice whose page was read (extract.py) and that has a 신청마감 ahead gets a reply under its own
Discord message at D-3 and again at D-1: "⏰ 신청 마감 D-3 · 11/18(수) 24:00까지". The job runs on weekdays
only, so a level goes out on the last run on or before its day, never after it: a Tuesday deadline's
D-3 (a Saturday) goes out on Friday as "D-4". Two levels due in one run (a Monday deadline, on
Friday) make one reply.

This Lambda only finds what is due and puts "remind" jobs on the Discord queue. The sender
(discord.py) posts them under the same rate limiting as every other job, after checking that the
notice is still up, its deadline unchanged and its message still there, and records each level in
the delivery table, so a notice gets each level at most once. Replies mention nobody. Removed
notices, seed rows (never announced) and the FAQ are skipped here already. While the
/kw/collector/notify switch is off nothing is sent.

The same loop finds notices whose last 신청마감 passed in the last CLOSE_LOOKBACK_DAYS days and puts a "close"
job on the queue for each: the sender turns the message's embed grey with "마감됨", quietly. A run that
failed (after its retries: one by the schedule, one by Lambda) is made up by the next one; the jobs repeat on every run in the
window, and the sender closes each deadline once (closed_at), so the repeats cost a record read and no PATCH.

Neither job is made from facts the embed wouldn't show (extract.sure: confidence under extract.MIN_CONFIDENCE,
or a 신청마감 two reads dated differently); the sender checks again. Those are counted (RemindSkippedUnsure).
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime

import boto3
from boto3.dynamodb.conditions import Attr, Key

from kwcampus import params
from kwcampus.config import KST, NOTIFY_ENABLED_PARAM, PUBLIC_TABLE
from kwcampus.dispatcher import send_jobs
from kwcampus.extract import next_application, parse_at, sure
from kwcampus.obs import log, metrics
from kwcampus.public_data import SOURCES
from kwcampus.routing import channel_for

LEVELS = (3, 1)  # D-3 and D-1
CLOSE_LOOKBACK_DAYS = 7  # a deadline that passed this many days ago or fewer still gets its close job


def gap_to_next_run(today: date) -> int:
    """Days from this run to the next weekday run (Friday: 3)."""
    return {4: 3, 5: 2}.get(today.weekday(), 1)


def due_levels(days_left: int, gap: int) -> list[int]:
    """Levels whose day is today or falls before the next run."""
    return [level for level in LEVELS if days_left - gap < level <= days_left]


def just_closed(extracted: object, today: date) -> dict | None:
    """The last 신청마감, when every one has passed, the latest within CLOSE_LOOKBACK_DAYS before today."""
    if not isinstance(extracted, dict) or next_application(extracted, today) is not None:
        return None
    past = [d for d in extracted.get("deadlines") or [] if d.get("kind") == "신청마감" and parse_at(d.get("at"))]
    last = max(past, key=lambda d: str(d["at"]), default=None)
    if last is None:
        return None
    days_ago = (today - parse_at(last["at"])[0]).days
    return last if 1 <= days_ago <= CLOSE_LOOKBACK_DAYS else None


def jobs_for(items: list[dict], today: date, now_ts: float | None = None) -> list[dict]:
    now_ts = time.time() if now_ts is None else now_ts
    gap, jobs, unsure = gap_to_next_run(today), [], 0
    for item in items:
        if item.get("removed") or item.get("seed") or (item.get("ttl") and int(item["ttl"]) <= now_ts):
            continue
        channel = channel_for(str(item.get("category_id") or ""))
        if channel is None:
            continue
        key, facts = {"PK": item["PK"], "SK": item["SK"]}, item.get("extracted")
        job = None
        deadline = next_application(facts, today)
        if deadline is None:
            if closed := just_closed(facts, today):
                job = {"action": "close", "key": key, "channel": channel, "at": closed["at"]}
        elif levels := due_levels((parse_at(deadline["at"])[0] - today).days, gap):
            job = {"action": "remind", "key": key, "channel": channel, "levels": levels, "at": deadline["at"]}
        if job and not sure(facts, "신청마감"):
            unsure += 1  # the embed doesn't show these facts: no reminder, no 마감됨 from them
        elif job:
            jobs.append(job)
    if unsure:
        log("remind_unsure", skipped=unsure)
        metrics(RemindSkippedUnsure=unsure)
    return jobs


def _items(table) -> list[dict]:
    """Notices with extracted facts, every source."""
    items = []
    for source in SOURCES:
        kwargs = {"KeyConditionExpression": Key("PK").eq(f"SRC#{source}") & Key("SK").begins_with("N#"),
                  "FilterExpression": Attr("extracted").exists()}
        while True:
            page = table.query(**kwargs)
            items.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return items


def handler(event, context):
    if not params.is_true(NOTIFY_ENABLED_PARAM):
        log("remind_skip", reason="notify_off")
        return {"status": "notify_off"}
    table = boto3.resource("dynamodb").Table(PUBLIC_TABLE)
    items = _items(table)
    jobs = jobs_for(items, datetime.now(UTC).astimezone(KST).date())
    if jobs:
        sqs = boto3.client("sqs")
        for start in range(0, len(jobs), 10):
            send_jobs(sqs, jobs[start : start + 10])
    log("remind_ok", notices=len(items), jobs=len(jobs))
    metrics(RemindJobs=len(jobs))
    return {"status": "ok", "jobs": len(jobs)}
