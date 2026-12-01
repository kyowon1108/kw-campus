"""kw-opsalarm (opsalarm.py): a kw-* alarm going into ALARM, told in #운영 at once, once per firing."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
import test_opsdigest
from test_opsdigest import posted

from kwcampus import dispatcher, opsalarm
from kwcampus.config import KST

ops = test_opsdigest.ops  # the Discord queues and kw-public, under moto

HOUR = 3600
T0 = int(datetime(2026, 12, 1, 3, 5, tzinfo=KST).timestamp())


def sns_alarm(name: str = "kw-bridge-5xx", new: str = "ALARM", old: str = "OK", value: str = "12.0",
              at: str = "2026-11-30T18:05:00.000+0000") -> dict:
    return {"AlarmName": name, "NewStateValue": new, "OldStateValue": old, "StateChangeTime": at,
            "NewStateReason": f"Threshold Crossed: 1 datapoint [{value} (30/11/26 18:00:00)] was greater than or "
                              "equal to the threshold (3.0).",
            "Trigger": {"MetricName": "5xx", "Namespace": "AWS/ApiGateway", "Statistic": "SUM", "Period": 300,
                        "EvaluationPeriods": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold",
                        "Threshold": 3.0}}


def test_alarm_message_is_one_short_line():
    assert opsalarm.alarm_message(sns_alarm()) == "🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건, 기준 3)"
    hourly = {**sns_alarm(name="kw-collector-needs-human", value="1.0"),
              "Trigger": {"Period": 3600, "Threshold": 1.0}}
    assert opsalarm.alarm_message(hourly, held=14) == (
        "🚨 kw-collector-needs-human 알람이 울렸어요 (1시간에 1건, 기준 1) · 지난 알림 뒤 6시간 동안 14번 더")
    bare = {"AlarmName": "kw-stream-dlq", "NewStateReason": "", "Trigger": {"Period": 300, "Threshold": 1}}
    assert opsalarm.alarm_message(bare) == "🚨 kw-stream-dlq 알람이 울렸어요 (기준 1)"


def test_an_unreadable_first_value_leaves_the_count_out_but_still_posts(ops):
    for value in (".", "..", "-", "1.2.3", "nan", "inf"):
        assert opsalarm.alarm_message(sns_alarm(value=value)) == "🚨 kw-bridge-5xx 알람이 울렸어요 (기준 3)"
    odd = {**sns_alarm(), "Trigger": {"Period": 300, "Threshold": "?"}}
    assert opsalarm.alarm_message(odd) == "🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건)"
    assert opsalarm.on_alarm(sns_alarm(value="."), ops["public"], ops["sqs"], T0, "c1") == "posted"
    [job] = posted(ops)
    assert job["content"] == "🚨 kw-bridge-5xx 알람이 울렸어요 (기준 3)"


def test_an_unreadable_period_leaves_only_the_span_out(ops):
    for period in ("300", "300.0", 300.0):
        message = opsalarm.alarm_message({**sns_alarm(), "Trigger": {"Period": period, "Threshold": 3.0}})
        assert message == "🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건, 기준 3)"
    for period in ("5m", "", None, "nan", "inf", [], 0, -60):
        message = opsalarm.alarm_message({**sns_alarm(), "Trigger": {"Period": period, "Threshold": 3.0}})
        assert message == "🚨 kw-bridge-5xx 알람이 울렸어요 (12건, 기준 3)"
    assert opsalarm.on_alarm({**sns_alarm(), "Trigger": {"Period": "x"}}, ops["public"], ops["sqs"], T0, "c1") == "posted"
    [job] = posted(ops)
    assert job["content"] == "🚨 kw-bridge-5xx 알람이 울렸어요 (12건)"


def test_an_alarm_posts_once_ok_is_ignored_and_flaps_are_held_then_counted(ops):
    public, sqs = ops["public"], ops["sqs"]
    on = opsalarm.on_alarm
    assert on(sns_alarm(), public, sqs, T0, "c1") == "posted"
    [job] = posted(ops)
    assert job == {"action": "ops", "channel": "ops", "id": "alarm|kw-bridge-5xx|c1",
                   "content": "🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 12건, 기준 3)"}
    # back to OK, INSUFFICIENT_DATA, an alarm not ours: nothing, not even counted
    assert on(sns_alarm(new="OK", old="ALARM"), public, sqs, T0 + 60, "c2") == "ignored"
    assert on(sns_alarm(new="INSUFFICIENT_DATA"), public, sqs, T0 + 60, "c3") == "ignored"
    assert on(sns_alarm(name="other-alarm"), public, sqs, T0 + 60, "c4") == "ignored"
    # it fires again within 6 hours: held and counted; the same notification again counts once
    assert on(sns_alarm(value="7.0"), public, sqs, T0 + HOUR, "c5") == "held"
    assert on(sns_alarm(value="7.0"), public, sqs, T0 + HOUR, "c5") == "duplicate"
    assert on(sns_alarm(), public, sqs, T0 + 5 * HOUR, "c6") == "held"
    assert posted(ops) == []
    row = public.get_item(Key={"PK": "MARK#alarm/kw-bridge-5xx", "SK": "STATE"})["Item"]
    assert (int(row["posted_at"]), int(row["held"])) == (T0, 2)
    assert set(row) == {"PK", "SK", "posted_at", "held", "last_change"}  # no notice text, no user data
    # after 6 hours it posts again, with what it held back
    assert on(sns_alarm(value="20.0"), public, sqs, T0 + 6 * HOUR, "c7") == "posted"
    [job] = posted(ops)
    assert job["content"] == "🚨 kw-bridge-5xx 알람이 울렸어요 (5분에 20건, 기준 3) · 지난 알림 뒤 6시간 동안 2번 더"
    row = public.get_item(Key={"PK": "MARK#alarm/kw-bridge-5xx", "SK": "STATE"})["Item"]
    assert (int(row["posted_at"]), int(row["held"])) == (T0 + 6 * HOUR, 0)
    # each alarm on its own row
    assert on(sns_alarm(name="kw-bridge-errors"), public, sqs, T0 + 6 * HOUR, "c8") == "posted"


def test_a_redelivered_alarm_posts_once(ops):
    """SNS or Lambda delivering the same notification twice: one post (and the sender's nonce covers a race)."""
    public, sqs = ops["public"], ops["sqs"]
    assert opsalarm.on_alarm(sns_alarm(), public, sqs, T0, "c1") == "posted"
    assert opsalarm.on_alarm(sns_alarm(), public, sqs, T0 + 30, "c1") == "duplicate"
    assert len(posted(ops)) == 1


def test_a_late_delivery_of_an_older_firing_is_not_counted_again(ops):
    """SNS may deliver an older firing after a newer one: StateChangeTime at or before the last one seen (as times,
    whatever their spelling) neither posts nor adds to the held count."""
    public, sqs = ops["public"], ops["sqs"]
    t1, t2, t3 = "2026-11-30T18:05:00.000+0000", "2026-11-30T19:05:00.000+0000", "2026-11-30T20:05:00.000+0000"
    assert opsalarm.on_alarm(sns_alarm(at=t1), public, sqs, T0, t1) == "posted"
    assert opsalarm.on_alarm(sns_alarm(at=t3), public, sqs, T0 + HOUR, t3) == "held"
    assert opsalarm.on_alarm(sns_alarm(at=t2), public, sqs, T0 + HOUR, t2) == "duplicate"  # older, late
    assert opsalarm.on_alarm(sns_alarm(at=t1), public, sqs, T0 + HOUR, t1) == "duplicate"
    same_time = "2026-11-30T21:05:00+01:00"  # t3 spelled another way
    assert opsalarm.on_alarm(sns_alarm(at=same_time), public, sqs, T0 + HOUR, same_time) == "duplicate"
    row = public.get_item(Key={"PK": "MARK#alarm/kw-bridge-5xx", "SK": "STATE"})["Item"]
    assert int(row["held"]) == 1 and row["last_change"] == t3
    # and after the quiet hours an older firing still doesn't post
    assert opsalarm.on_alarm(sns_alarm(at=t2), public, sqs, T0 + 7 * HOUR, t2) == "duplicate"
    assert len(posted(ops)) == 1
    assert opsalarm.change_ms("2026-11-30T18:05:00.000+0000") == opsalarm.change_ms("2026-11-30T18:05:00Z")
    assert opsalarm.change_ms("c1") is None


def test_a_failed_send_gives_the_claim_back_so_the_retry_posts(ops, monkeypatch):
    public, sqs = ops["public"], ops["sqs"]
    assert opsalarm.on_alarm(sns_alarm(), public, sqs, T0, "c1") == "posted"
    assert opsalarm.on_alarm(sns_alarm(), public, sqs, T0 + HOUR, "c2") == "held"
    posted(ops)

    def broken(sqs, jobs):
        raise RuntimeError("SQS rejected 1 Discord jobs")

    monkeypatch.setattr(opsalarm, "send_jobs", broken)
    with pytest.raises(RuntimeError):
        opsalarm.on_alarm(sns_alarm(), public, sqs, T0 + 7 * HOUR, "c3")
    row = public.get_item(Key={"PK": "MARK#alarm/kw-bridge-5xx", "SK": "STATE"})["Item"]
    assert (int(row["posted_at"]), int(row["held"])) == (T0, 1) and "last_change" not in row
    monkeypatch.undo()
    monkeypatch.setattr(dispatcher, "DISCORD_QUEUE_URL", ops["queue"])
    assert opsalarm.on_alarm(sns_alarm(), public, sqs, T0 + 7 * HOUR, "c3") == "posted"  # Lambda's retry
    [job] = posted(ops)
    assert job["content"].endswith("· 지난 알림 뒤 6시간 동안 1번 더")


def test_the_alarm_handler_reads_sns_records(ops, monkeypatch, capsys):
    monkeypatch.setattr(opsalarm, "PUBLIC_TABLE", "kw-public")
    events = {"Records": [
        {"EventSource": "aws:sns", "Sns": {"MessageId": "m1", "Message": json.dumps(sns_alarm())}},
        {"EventSource": "aws:sns", "Sns": {"MessageId": "m2", "Message": json.dumps(sns_alarm(new="OK", old="ALARM"))}},
        {"EventSource": "aws:sns", "Sns": {"MessageId": "m3", "Message": "not json"}},
    ]}
    assert opsalarm.handler(events, None) == {"status": "ok", "outcomes": ["posted", "ignored", "not_alarm"]}
    [job] = posted(ops)
    assert job["id"] == "alarm|kw-bridge-5xx|2026-11-30T18:05:00.000+0000"
    assert '"event": "ops_alarm", "alarm": "kw-bridge-5xx", "state": "ALARM", "outcome": "posted"' in \
        capsys.readouterr().out
