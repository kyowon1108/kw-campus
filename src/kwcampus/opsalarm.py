"""Lambda (kw-opsalarm) on the kw-alarms SNS topic: a kw-* alarm going into ALARM, told in #운영 at once.

Each SNS record's Message is CloudWatch's alarm JSON. An alarm going into ALARM becomes one "ops" job on the
Discord queue ("🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건, 기준 3)"), at most one per alarm per ALARM_QUIET;
firings held back in between are counted on the alarm's state row in kw-public (MARK#alarm/<name>: posted_at,
held, last_change and last_change_ms) and told with the next one. The same notification delivered twice counts
once and posts once, and a late delivery of an older firing (StateChangeTime at or before the last one seen,
compared as times) counts not at all. A first value in NewStateReason that isn't a number leaves the "N건" part
out; the alarm still posts. Alarm names and numbers only.

The sender (discord.py) posts the job to the "ops" channel; this function holds no Discord secret. The
morning digest (opsdigest.py) counts the same alarms' firings from their history.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime

import boto3
from botocore.exceptions import ClientError

from kwcampus.config import PUBLIC_TABLE
from kwcampus.dispatcher import send_jobs
from kwcampus.obs import log

ALARM_PREFIX = "kw-"
ALARM_QUIET = 6 * 3600  # one #운영 line per alarm per 6 hours
ALARM_MARK = "MARK#alarm/"  # + alarm name: the alarm's state row in kw-public (its grant: these rows only)

_FIRST_VALUE = re.compile(r"\[(-?[0-9.]+(?:[eE][-+]?[0-9]+)?) \(")  # NewStateReason: "... 1 datapoint [12.0 (01/12/26 ..."


def _number(value) -> str | None:
    """"12", "2.5"; None for what isn't a finite number (the reason's regex can catch a lone ".")."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return str(int(n)) if n.is_integer() else f"{n:.1f}"


def _span(seconds) -> str | None:
    """A Period ("300", 300, "300.0", Decimal) as "5분" or "1시간"; None when it isn't a positive number."""
    try:
        s = int(float(seconds))
    except (TypeError, ValueError, OverflowError):
        return None
    if s <= 0:
        return None
    return f"{s // 3600}시간" if s % 3600 == 0 else f"{s // 60}분"


def alarm_message(alarm: dict, held: int = 0) -> str:
    """"🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건, 기준 3)", and how many firings were held back since the last
    one. Built from the SNS alarm JSON: its name, the first datapoint in NewStateReason and Trigger's threshold."""
    trigger = alarm.get("Trigger") if isinstance(alarm.get("Trigger"), dict) else {}
    parts = []
    found = _FIRST_VALUE.search(str(alarm.get("NewStateReason") or ""))
    value = _number(found.group(1)) if found else None
    if value is not None:  # an unreadable value: the "N건" part is left out; an unreadable period, its span
        span = _span(trigger.get("Period"))
        parts.append(f"{span}에 {value}건" if span else f"{value}건")
    if (threshold := _number(trigger.get("Threshold"))) is not None:
        parts.append(f"기준 {threshold}")
    text = f"🚨 {alarm['AlarmName']} 알람이 울렸어요" + (f" ({', '.join(parts)})" if parts else "")
    return text + (f" · 지난 알림 뒤 {ALARM_QUIET // 3600}시간 동안 {held}번 더" if held else "")


def _failed_condition(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def change_ms(change: str) -> int | None:
    """A StateChangeTime ("2026-11-30T18:05:00.000+0000") as epoch milliseconds, None when it isn't one."""
    try:
        at = datetime.fromisoformat(change)
    except ValueError:
        return None
    return int((at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp() * 1000)


def on_alarm(alarm: dict, public, sqs, now: int, change: str) -> str:
    """One alarm notification. Posts when the alarm went into ALARM and none was posted for it in the last
    ALARM_QUIET; otherwise counts it on the alarm's row (MARK#alarm/<name>). `change` tells one firing from
    another (the state change time): the same notification delivered twice counts once and posts once, and
    a late delivery of an older firing (its StateChangeTime at or before the last one seen, kept as
    last_change_ms) counts not at all."""
    name = str(alarm.get("AlarmName") or "")
    if (not name.startswith(ALARM_PREFIX) or alarm.get("NewStateValue") != "ALARM"
            or alarm.get("OldStateValue") == "ALARM"):
        return "ignored"  # back to OK, INSUFFICIENT_DATA, or not ours
    key = {"PK": f"{ALARM_MARK}{name}", "SK": "STATE"}
    new = "(attribute_not_exists(last_change) OR last_change <> :c)"
    values, also = {":c": change}, ""
    if (ms := change_ms(change)) is not None:  # times compared as times, not as strings
        new += " AND (attribute_not_exists(last_change_ms) OR last_change_ms < :ms)"
        values[":ms"], also = ms, ", last_change_ms = :ms"
    try:  # the claim: conditional, so two deliveries at once post once
        old = public.update_item(
            Key=key, UpdateExpression="SET posted_at = :now, held = :zero, last_change = :c" + also,
            ConditionExpression=f"(attribute_not_exists(posted_at) OR posted_at <= :cutoff) AND {new}",
            ExpressionAttributeValues={":now": now, ":zero": 0, ":cutoff": now - ALARM_QUIET, **values},
            ReturnValues="ALL_OLD").get("Attributes") or {}
    except ClientError as e:
        if not _failed_condition(e):
            raise
        try:
            public.update_item(Key=key, UpdateExpression="ADD held :one SET last_change = :c" + also,
                               ConditionExpression=new, ExpressionAttributeValues={":one": 1, **values})
        except ClientError as again:
            if not _failed_condition(again):
                raise
            return "duplicate"
        return "held"
    held = int(old.get("held") or 0)
    try:
        send_jobs(sqs, [{"action": "ops", "channel": "ops", "content": alarm_message(alarm, held),
                         "id": f"alarm|{name}|{change}"}])
    except Exception:
        # give the claim back (and the count), so the retry of this delivery can post
        values = {":now": now, ":c": change, ":h": held}
        sets, removes = [], ["last_change"]
        for attr, placeholder in (("posted_at", ":p"), ("last_change_ms", ":m")):
            if old.get(attr) is not None:
                sets.append(f"{attr} = {placeholder}")
                values[placeholder] = old[attr]
            else:
                removes.append(attr)
        restore = (f"SET {', '.join(sets)} " if sets else "") + f"ADD held :h REMOVE {', '.join(removes)}"
        try:
            public.update_item(Key=key, UpdateExpression=restore, ExpressionAttributeValues=values,
                               ConditionExpression="posted_at = :now AND last_change = :c")
        except ClientError:
            pass  # someone else moved on meanwhile; the original failure is what matters
        raise
    return "posted"


def handler(event, context):
    """SNS (kw-alarms) → Lambda: each record's Message is CloudWatch's alarm JSON."""
    public, sqs = boto3.resource("dynamodb").Table(PUBLIC_TABLE), boto3.client("sqs")
    now = int(datetime.now(UTC).timestamp())
    outcomes = []
    for record in event.get("Records") or []:
        sns = record.get("Sns") or {}
        try:
            alarm = json.loads(sns.get("Message") or "")
        except ValueError:
            alarm = None
        if not isinstance(alarm, dict):
            outcomes.append("not_alarm")
            continue
        change = str(alarm.get("StateChangeTime") or sns.get("MessageId") or now)
        outcome = on_alarm(alarm, public, sqs, now, change)
        log("ops_alarm", alarm=str(alarm.get("AlarmName") or ""), state=str(alarm.get("NewStateValue") or ""),
            outcome=outcome)
        outcomes.append(outcome)
    return {"status": "ok", "outcomes": outcomes}
