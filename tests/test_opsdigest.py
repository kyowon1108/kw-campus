"""The morning #운영 digest: counts only, one line when all is well, and the sender posts it to #운영 alone."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import boto3
import pytest

from kwcampus import discord, dispatcher, invites, opsdigest, public_data
from kwcampus.config import KST

TUESDAY = datetime(2026, 11, 10, 8, 40, tzinfo=KST)  # covers Monday 11/9
MONDAY = datetime(2026, 11, 9, 8, 40, tzinfo=KST)  # covers Friday 11/6 to Sunday 11/8
MEMBER = "123456789012345678"


def went(old: str, new: str, summary: bool = False) -> dict:
    """One StateUpdate history item, as DescribeAlarmHistory gives it."""
    if summary:  # no HistoryData: the summary line alone
        return {"HistoryItemType": "StateUpdate", "HistorySummary": f"Alarm updated from {old} to {new}"}
    return {"HistoryItemType": "StateUpdate", "HistorySummary": f"Alarm updated from {old} to {new}",
            "HistoryData": json.dumps({"version": "1.0", "oldState": {"stateValue": old},
                                       "newState": {"stateValue": new}})}


class FakeCloudWatch:
    """fired: how many times each alarm went OK → ALARM (and back) in the period; in_alarm: alarms in ALARM now.
    kw-quiet is there too, never firing."""

    def __init__(self, sums: dict[str, int] | None = None, fired: dict[str, int] | None = None,
                 in_alarm: tuple[str, ...] = (), fail: bool = False, updated: dict[str, object] | None = None):
        self.sums, self.fired, self.in_alarm, self.fail = sums or {}, fired or {}, set(in_alarm), fail
        # StateUpdatedTimestamp: an alarm that fired was updated in the period, the others long before
        self.updated = updated or {}
        self.asked: list[dict] = []
        self.history_asked: list[dict] = []

    def get_metric_data(self, **kwargs):
        if self.fail:
            raise RuntimeError("cloudwatch down")
        self.asked.append(kwargs)
        return {"MetricDataResults": [
            {"Id": q["Id"], "Values": [self.sums[q["MetricStat"]["Metric"]["MetricName"]]]
             if q["MetricStat"]["Metric"]["MetricName"] in self.sums else []}
            for q in kwargs["MetricDataQueries"]]}

    def describe_alarms(self, **kwargs):
        if self.fail:
            raise RuntimeError("cloudwatch down")
        assert kwargs == {"AlarmNamePrefix": "kw-"}  # every state: one stuck in ALARM still counts
        names = sorted({*self.fired, *self.in_alarm, "kw-quiet"})
        long_ago = datetime(2026, 1, 1, tzinfo=UTC)
        return {"MetricAlarms": [{"AlarmName": n, "StateValue": "ALARM" if n in self.in_alarm else "OK",
                                  **({"StateUpdatedTimestamp": self.updated.get(n, TUESDAY - timedelta(hours=12)
                                                                                if n in self.fired else long_ago)}
                                     if self.updated.get(n, "") is not None else {})}
                                 for n in names]}

    def describe_alarm_history(self, **kwargs):
        self.history_asked.append(kwargs)
        assert kwargs["HistoryItemType"] == "StateUpdate" and kwargs["AlarmName"].startswith("kw-")
        items = []
        for _ in range(self.fired.get(kwargs["AlarmName"], 0)):
            items += [went("ALARM", "OK"), went("OK", "ALARM")]
        return {"AlarmHistoryItems": items}


@pytest.fixture
def ops(aws, monkeypatch):
    sqs = aws["sqs"]
    queue = sqs.create_queue(QueueName="kw-discord")["QueueUrl"]
    dlq = sqs.create_queue(QueueName="kw-discord-dlq")["QueueUrl"]
    monkeypatch.setattr(dispatcher, "DISCORD_QUEUE_URL", queue)
    monkeypatch.setattr(opsdigest, "DISCORD_QUEUE_URL", queue)
    monkeypatch.setenv("KW_DISCORD_DLQ_URL", dlq)
    bridge = boto3.resource("dynamodb").create_table(
        TableName="kw-bridge",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST")
    return {"public": aws["public"], "bridge": bridge, "sqs": sqs, "queue": queue, "dlq": dlq}


def notice(public, source: str, post: str, first_seen: datetime, seed: bool = False, title: str = "공지") -> None:
    public.put_item(Item={"PK": f"SRC#{source}", "SK": f"N#{post}", "title": title, "seed": seed,
                          "first_seen": int(first_seen.timestamp())})


def healthy(public, now: datetime) -> None:
    """Every watched board has something new from the day before."""
    for source in public_data.SOURCES:
        notice(public, source, "1", now - timedelta(hours=20))


def posted(ops) -> list[dict]:
    messages = ops["sqs"].receive_message(QueueUrl=ops["queue"], MaxNumberOfMessages=10).get("Messages", [])
    return [json.loads(m["Body"]) for m in messages]


def test_all_well_is_two_short_lines(ops):
    healthy(ops["public"], TUESDAY)
    notice(ops["public"], "kw-notice", "2", TUESDAY - timedelta(days=3), seed=False)  # before the period
    notice(ops["public"], "kw-notice", "3", TUESDAY - timedelta(hours=20), seed=True)  # a seed row
    ops["bridge"].put_item(Item={"PK": "DINVITES#2026-11-09", "SK": "META", "n": 3})
    ops["bridge"].put_item(Item={"PK": "DINVITES#2026-11-10", "SK": "META", "n": 1})  # this morning: tomorrow's
    cw = FakeCloudWatch({"ExtractOk": 9, "ExtractSkippedCap": 2})
    out = opsdigest.run(TUESDAY, ops["public"], ops["bridge"], cw, ops["sqs"])
    assert out == {"status": "ok", "fine": True, "unread": 0}
    [job] = posted(ops)
    watched = len([s for s in public_data.SOURCES if s not in opsdigest.NOT_WATCHED])
    assert job == {"action": "ops", "channel": "ops", "id": "digest|2026-11-10",
                   "content": f"✅ 어제 이상 없음 · 새 공지 {watched} · 초대 3\n"
                              f"읽기: 새 {watched} · 완료 0 · 일부 0 · 대기 {watched} · 제목만 0 · 큐 0(가장 오래 0시간) · "
                              "못 읽고 만료 0 · 다시 읽기 남음 미집계"}
    [asked] = cw.asked
    assert asked["StartTime"] == datetime(2026, 11, 9, tzinfo=KST) and asked["EndTime"] == datetime(2026, 11, 10,
                                                                                                    tzinfo=KST)
    assert {q["MetricStat"]["Period"] for q in asked["MetricDataQueries"]} == {86400}


def test_the_notice_query_asks_for_the_granted_attributes_only(ops):
    """infra grants this Query dynamodb:Attributes = PK, SK, first_seen, seed, removed (test_stack) and
    Select = SPECIFIC_ATTRIBUTES."""
    notice(ops["public"], "kw-notice", "1", TUESDAY - timedelta(hours=3), title="제목은 읽지 않음")
    asked = []
    real = ops["public"].query

    class Spy:
        def query(self, **kwargs):
            asked.append(kwargs)
            return real(**kwargs)

    newest, fresh, read = opsdigest._seen(Spy(), "kw-notice", 0, 2**40)
    assert (newest, fresh, dict(read)) == (int((TUESDAY - timedelta(hours=3)).timestamp()), 1, {"pending": 1})
    [kwargs] = asked
    assert kwargs["Select"] == "SPECIFIC_ATTRIBUTES"
    names = kwargs["ExpressionAttributeNames"]
    assert sorted(names[n.strip()] for n in kwargs["ProjectionExpression"].split(",")) == sorted(
        opsdigest.QUERY_ATTRIBUTES) == ["extract_v", "first_seen", "read", "removed", "seed"]
    assert "title" not in json.dumps(real(**kwargs)["Items"], default=str)


def test_monday_covers_friday_to_sunday(ops):
    healthy(ops["public"], MONDAY)
    for day, n in (("2026-11-06", 2), ("2026-11-07", 1), ("2026-11-08", 4), ("2026-11-05", 50)):
        ops["bridge"].put_item(Item={"PK": f"DINVITES#{day}", "SK": "META", "n": n})
    cw = FakeCloudWatch()
    opsdigest.run(MONDAY, ops["public"], ops["bridge"], cw, ops["sqs"])
    [job] = posted(ops)
    first = job["content"].splitlines()[0]
    assert first.startswith("✅ 금~일 이상 없음 · ") and first.endswith("· 초대 7")
    assert {q["MetricStat"]["Period"] for q in cw.asked[0]["MetricDataQueries"]} == {3 * 86400}


def test_problems_get_a_short_report_with_counts_and_names_only(ops):
    public, now = ops["public"], TUESDAY
    healthy(public, now)
    notice(public, "kw-notice", "9", now - timedelta(hours=10), title="홍길동 장학생 선발 명단")
    public.put_item(Item={"PK": "SRC#dept-ee", "SK": "STATE", "disabled": True})
    public.put_item(Item={"PK": "SRC#dept-law", "SK": "STATE", "not_before": int((now + timedelta(hours=2)).timestamp())})
    public.put_item(Item={"PK": "ORIGIN#61.111.8.4", "SK": "STATE",
                          "cooldown_until": int((now + timedelta(minutes=30)).timestamp())})
    public.delete_item(Key={"PK": "SRC#dept-kwgame", "SK": "N#1"})
    notice(public, "dept-kwgame", "1", now - timedelta(days=40))  # quiet for 40 days
    ops["sqs"].send_message(QueueUrl=ops["dlq"], MessageBody="{}")
    invites.issue(ops["bridge"], MEMBER, "https://bridge.example.com", now=int((now - timedelta(days=1)).timestamp()))
    cw = FakeCloudWatch({"ExtractOk": 5, "ExtractFail": 2, "ExtractRefused": 1, "ExtractSkippedCap": 0,
                         "DiscordRetries": 4}, fired={"kw-discord-dlq": 2, "kw-collector-needs-human": 5})
    out = opsdigest.run(now, public, ops["bridge"], cw, ops["sqs"])
    assert out["fine"] is False
    [job] = posted(ops)
    text = job["content"]
    # one new notice per watched board, kwgame's is 40 days old, the main board has one more
    new = len([s for s in public_data.SOURCES if s not in opsdigest.NOT_WATCHED]) - 1 + 1
    assert text.splitlines() == [
        "⚠️ 어제 확인할 게 있어요",
        f"- 게시판: 꺼짐 1 (dept-ee) · 잠시 멈춤 2 (61.111.8.4, dept-law) · 조용한 게시판 1 · 새 공지 {new}",
        "- 공지 읽기: 완료 5 · 실패 3 · 한도로 미룸 0",
        (f"- 읽기 상태: 새 {new} · 완료 0 · 일부 0 · 대기 {new} · 제목만 0 · 큐 0(가장 오래 0시간) · 못 읽고 만료 0 · "
         "다시 읽기 남음 미집계"),
        "- 디스코드: 대기 0 · 실패 1 · 재시도 4",
        "- 초대: 1 (전체 1)",
        "- 알람: kw-collector-needs-human 5번, kw-discord-dlq 2번",
    ]
    assert "홍길동" not in text and MEMBER not in text and len(text) < 2000


def test_a_part_that_cannot_be_read_says_so_and_the_rest_still_goes_out(ops, capsys):
    healthy(ops["public"], TUESDAY)
    out = opsdigest.run(TUESDAY, ops["public"], ops["bridge"], FakeCloudWatch(fail=True), ops["sqs"])
    assert out == {"status": "ok", "fine": False, "unread": 2}
    [job] = posted(ops)
    lines = job["content"].splitlines()
    assert "- 공지 읽기: 확인 못 함" in lines and "- 알람: 확인 못 함" in lines
    assert lines[1].startswith("- 게시판: 꺼짐 0 · 잠시 멈춤 0")
    assert '"event": "ops_digest_part_failed", "part": "metrics", "error": "RuntimeError"' in capsys.readouterr().out


def test_a_backlog_is_worth_a_look(ops):
    healthy(ops["public"], TUESDAY)
    for i in range(opsdigest.BACKLOG_WARN):
        ops["sqs"].send_message(QueueUrl=ops["queue"], MessageBody=json.dumps({"n": i}))
    text, fine = opsdigest.compose("어제", {"off": [], "paused": [], "stale": 0, "new": 1},
                                   dict.fromkeys(opsdigest.EXTRACT_METRICS, 0),
                                   opsdigest.queues(ops["sqs"]), {"period": 0, "total": 0}, {})
    assert not fine and f"- 디스코드: 대기 {opsdigest.BACKLOG_WARN} · 실패 0 · 재시도 0" in text


def test_long_name_lists_are_cut():
    text, _ = opsdigest.compose("어제", {"off": [f"dept-{i}" for i in range(8)], "paused": [], "stale": 0, "new": 0},
                                dict.fromkeys(opsdigest.EXTRACT_METRICS, 0), {"waiting": 0, "dead": 0},
                                {"period": 0, "total": 0}, {})
    assert "꺼짐 8 (dept-0, dept-1, dept-2, dept-3, dept-4 외 3)" in text


def test_every_collector_server_is_watched():
    from kwcampus import deptboards, wixfeeds

    assert set(opsdigest.origins()) >= {"www.kw.ac.kr", deptboards.SERVER_E1, deptboards.SERVER_E2,
                                        deptboards.SERVER_E3, deptboards.SERVER_E4,
                                        *(f.host for f in wixfeeds.FEEDS)}
    assert {b.server for b in deptboards.BOARDS} <= set(opsdigest.origins())


# --- the sender's side ---------------------------------------------------------------------------------

class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, method, path, token, body=None, timeout=10):
        self.calls.append((method, path, body))
        return {"id": "1"}


def test_the_sender_posts_an_ops_job_to_the_ops_channel_only_and_pings_nobody(aws):
    send = Recorder()
    channels = {"notice": "201", "ops": "501"}
    job = {"action": "ops", "channel": "notice", "content": "@everyone ✅ 어제 이상 없음", "id": "digest|2026-11-10"}
    outcome = discord.handle_job(job, aws["public"], aws["delivery"], "token", channels, send=send)
    assert outcome == "ops_posted"
    [(method, path, body)] = send.calls
    assert (method, path) == ("POST", "/channels/501/messages")  # whatever channel the job names
    assert body["allowed_mentions"] == {"parse": []} and body["flags"] == discord.SUPPRESS_EMBEDS
    assert body["enforce_nonce"] is True and body["nonce"] == discord._nonce("ops", "digest|2026-11-10")
    assert aws["delivery"].scan()["Items"] == []  # no delivery record for an ops message

    assert discord.handle_job(job, aws["public"], aws["delivery"], "token", {"notice": "201"}, send=send) == \
        "no_channel"
    assert discord.handle_job({**job, "content": "  "}, aws["public"], aws["delivery"], "token", channels,
                              send=send) == "empty"
    assert len(send.calls) == 1


def test_quiet_boards_alone_are_not_a_warning():
    from kwcampus import opsdigest

    text, fine = opsdigest.compose("어제", {"off": [], "paused": [], "stale": 29, "new": 13},
                                   {"ExtractOk": 0, "ExtractFail": 0, "ExtractRefused": 0, "ExtractSkippedCap": 0,
                                    "DiscordRetries": 0},
                                   {"waiting": 0, "dead": 0}, {"period": 0, "total": 7}, {})
    assert fine and text.startswith("✅ 어제 이상 없음")


def test_a_freshly_seeded_board_is_not_taken_for_a_live_one(ops):
    """A board's first read stores its old posts as seed rows: they say nothing about the board posting now."""
    notice(ops["public"], "council", "cl1", TUESDAY - timedelta(hours=20), seed=True)
    assert opsdigest._seen(ops["public"], "council", 0, 2**40)[:2] == (None, 0)
    notice(ops["public"], "council", "cl2", TUESDAY - timedelta(hours=10))
    assert opsdigest._seen(ops["public"], "council", 0, 2**40)[:2] == (int((TUESDAY - timedelta(hours=10)).timestamp()), 1)



def test_reading_health_counts_new_notices_by_how_they_were_read(ops, monkeypatch):
    """Done, partial, pending (no record yet, or a retry planned), title only; the queue and its oldest row; one
    notice whose queue row ran out unread is counted, but alone isn't worth a look (reading_worse)."""
    public, now = ops["public"], TUESDAY
    public.put_item(Item={"PK": "MARK#read-records", "SK": "SINCE",  # read records began a month ago
                          "at": int((TUESDAY - timedelta(days=30)).timestamp())})
    healthy(public, now)
    day = now - timedelta(hours=20)

    def read(post: str, record: dict | None, at=day, source="kw-notice"):
        public.put_item(Item={"PK": f"SRC#{source}", "SK": f"N#{post}", "seed": False, "first_seen": int(at.timestamp()),
                              **({"read": record} if record else {})})

    read("11", {"status": "complete"})
    read("12", {"status": "body_only"})
    read("13", {"status": "partial"})
    read("14", {"status": "partial", "retry_at": int((now + timedelta(hours=1)).timestamp())})  # still to come
    read("15", {"status": "title_only"}, source="internship")
    read("16", {"status": "privacy_skip"})
    read("17", {"status": "failed"})
    read("18", None, at=now - timedelta(days=15))  # its queue row ran out yesterday: never read
    read("19", {"status": "complete"}, at=now - timedelta(days=15))  # read in time: fine
    public.put_item(Item={"PK": "BODYQ", "SK": "SRC#kw-notice|N#14", "queued_at": int((now - timedelta(hours=5)).timestamp()),
                          "text": "never read by the digest"})
    out = opsdigest.run(now, public, ops["bridge"], FakeCloudWatch(), ops["sqs"])
    assert out["fine"] is True
    [job] = posted(ops)
    watched = len([s for s in public_data.SOURCES if s not in opsdigest.NOT_WATCHED])
    line = next(x for x in job["content"].splitlines() if x.startswith("읽기:"))
    assert line == (f"읽기: 새 {watched + 7} · 완료 3 · 일부 2 · 대기 {watched + 1} · 제목만 1 · "
                    "큐 1(가장 오래 5시간) · 못 읽고 만료 1 · 다시 읽기 남음 미집계")
    assert opsdigest.queue_health(public, now) == {"queue": 1, "oldest_h": 5}



def test_notices_from_before_read_records_are_neither_pending_nor_expired(ops):
    """A notice read before read records existed (extract_v, no `read`) is done; one first seen before them and
    never read (일반, the FAQ and the Wix feeds weren't queued then) never counts as expired."""
    public, now = ops["public"], TUESDAY
    healthy(public, now)
    public.put_item(Item={"PK": "SRC#kw-notice", "SK": "N#21", "seed": False, "extract_v": 1,
                          "first_seen": int((now - timedelta(hours=20)).timestamp())})
    public.put_item(Item={"PK": "SRC#kw-notice", "SK": "N#22", "seed": False,  # 일반, 2026-10-26: never queued
                          "first_seen": int((now - timedelta(days=15)).timestamp())})
    since = int(datetime(2026, 11, 8, 15, tzinfo=KST).timestamp())  # the deploy: the first read record written
    public.put_item(Item={"PK": "MARK#read-records", "SK": "SINCE", "at": since})
    _, _, read = opsdigest._seen(public, "kw-notice", int((now - timedelta(days=1)).timestamp()), int(now.timestamp()),
                                 since)
    assert read["done"] == 1 and read["expired"] == 0
    assert opsdigest.run(now, public, ops["bridge"], FakeCloudWatch(), ops["sqs"])["fine"] is True


def test_expired_counts_only_after_read_records_began_and_never_without_them(ops):
    """The cutoff is the first read record ever written (extract.mark_reads), not a date in the code: before
    any, nothing counts as expired; after, only notices first seen since then that were never read."""
    from kwcampus import extract

    public, now = ops["public"], datetime(2026, 11, 30, 8, 40, tzinfo=KST)
    healthy(public, now)
    seen = int((now - timedelta(days=15)).timestamp())  # its queue row ran out yesterday
    public.put_item(Item={"PK": "SRC#kw-notice", "SK": "N#31", "seed": False, "first_seen": seen})
    start, end = int((now - timedelta(days=1)).timestamp()), int(now.timestamp())
    assert extract.reads_since(public) is None
    assert opsdigest._seen(public, "kw-notice", start, end, extract.reads_since(public))[2]["expired"] == 0
    extract.mark_reads(public, now - timedelta(days=20))  # the deploy's first read record
    extract._marked.clear()
    extract.mark_reads(public, now)  # later ones never move it
    assert extract.reads_since(public) == int((now - timedelta(days=20)).timestamp())
    assert opsdigest._seen(public, "kw-notice", start, end, extract.reads_since(public))[2]["expired"] == 1
    for post in ("32", "33"):  # EXPIRED_WARN of them: reading got worse
        public.put_item(Item={"PK": "SRC#kw-notice", "SK": f"N#{post}", "seed": False, "first_seen": seen})
    assert opsdigest.run(now, public, ops["bridge"], FakeCloudWatch(), ops["sqs"])["fine"] is False


def test_a_retry_that_never_came_is_partial_not_pending(ops):
    public, now = ops["public"], TUESDAY
    fresh = int((now - timedelta(hours=20)).timestamp())
    for post, retry in (("41", now + timedelta(hours=2)), ("42", now - timedelta(days=3))):
        public.put_item(Item={"PK": "SRC#kw-notice", "SK": f"N#{post}", "seed": False, "first_seen": fresh,
                              "read": {"status": "partial", "retry_at": int(retry.timestamp())}})
    _, _, read = opsdigest._seen(public, "kw-notice", int((now - timedelta(days=1)).timestamp()), int(now.timestamp()),
                                 None, now.timestamp())
    assert (read["pending"], read["partial"]) == (1, 1)


# --- alarms in the digest: what fired in the period ------------------------------------------------------

def test_the_digest_counts_alarms_that_fired_in_the_period_not_just_those_on_now(ops):
    """A flapping alarm is OK again by 08:40: the history still shows it, one alarm at a time over the period."""
    healthy(ops["public"], TUESDAY)
    cw = FakeCloudWatch(fired={"kw-bridge-5xx": 14, "kw-bridge-errors": 12}, in_alarm=("kw-stream-dlq",))
    out = opsdigest.run(TUESDAY, ops["public"], ops["bridge"], cw, ops["sqs"])
    assert out["fine"] is False
    [job] = posted(ops)
    assert job["content"].splitlines()[0] == "⚠️ 어제 확인할 게 있어요"
    assert "- 알람: kw-bridge-5xx 14번, kw-bridge-errors 12번, kw-stream-dlq 계속" in job["content"].splitlines()
    # history only for alarms updated since the period began: kw-stream-dlq (in ALARM for days) and kw-quiet not
    assert {a["AlarmName"] for a in cw.history_asked} == {"kw-bridge-5xx", "kw-bridge-errors"}
    assert {(a["StartDate"], a["EndDate"]) for a in cw.history_asked} == {
        (datetime(2026, 11, 9, tzinfo=KST), datetime(2026, 11, 10, tzinfo=KST))}


def test_alarm_history_is_asked_only_for_alarms_updated_in_the_period():
    start, end = datetime(2026, 11, 9, tzinfo=KST), datetime(2026, 11, 10, tzinfo=KST)
    cw = FakeCloudWatch(fired={"kw-bridge-5xx": 2}, in_alarm=("kw-stream-dlq", "kw-odd"), updated={
        "kw-stream-dlq": start - timedelta(seconds=1),  # went into ALARM just before the period: still on
        "kw-quiet": None,  # no timestamp: asked, to be safe
        "kw-odd": "2026-11-09T03:00:00+00:00",  # a string, and naive or not, read as a time
        "kw-later": end + timedelta(hours=8)})  # changed after the period (this morning): it may have fired in it
    cw.fired["kw-later"] = 1
    assert opsdigest.alarms(cw, start, end) == {"kw-bridge-5xx": 2, "kw-stream-dlq": 0, "kw-odd": 0, "kw-later": 1}
    assert sorted(a["AlarmName"] for a in cw.history_asked) == ["kw-bridge-5xx", "kw-later", "kw-odd", "kw-quiet"]


def test_no_alarm_fired_is_none_and_fine(ops):
    healthy(ops["public"], TUESDAY)
    assert opsdigest.run(TUESDAY, ops["public"], ops["bridge"], FakeCloudWatch(), ops["sqs"])["fine"] is True
    assert opsdigest.alarm_line({}) == "없음"


def test_fired_reads_every_page_and_counts_only_moves_into_alarm():
    pages = [{"AlarmHistoryItems": [went("OK", "ALARM"), went("ALARM", "OK"), went("OK", "INSUFFICIENT_DATA")],
              "NextToken": "2"},
             {"AlarmHistoryItems": [went("INSUFFICIENT_DATA", "ALARM", summary=True), {"HistoryItemType": "StateUpdate"}]}]

    asked = []

    class Paged:
        def describe_alarm_history(self, **kwargs):
            asked.append(kwargs.get("NextToken"))
            return pages.pop(0)

    assert opsdigest.fired(Paged(), "kw-bridge-5xx", TUESDAY - timedelta(days=1), TUESDAY) == 2
    assert asked == [None, "2"]


def test_alarm_line_puts_the_noisiest_first_and_cuts_long_lists():
    counts = {f"kw-a{i}": i for i in range(1, 8)}
    assert opsdigest.alarm_line(counts) == "kw-a7 7번, kw-a6 6번, kw-a5 5번, kw-a4 4번, kw-a3 3번 외 2"


# --- ⚠️ only when reading got worse ----------------------------------------------------------------------

def _compose(expired: int, oldest_h: int):
    b = {"off": [], "paused": [], "stale": 0, "new": 5,
         "read": {"done": 3, "partial": 0, "pending": 2, "title": 0, "expired": expired}}
    return opsdigest.compose("어제", b, dict.fromkeys(opsdigest.EXTRACT_METRICS, 0), {"waiting": 0, "dead": 0},
                             {"period": 1, "total": 9}, {}, {"queue": 4, "oldest_h": oldest_h, "sweep": (10, True)})


def test_reading_is_an_info_line_until_it_gets_worse():
    text, fine = _compose(expired=opsdigest.EXPIRED_WARN - 1, oldest_h=opsdigest.QUEUE_AGE_WARN_H - 1)
    assert fine and text.splitlines() == [
        "✅ 어제 이상 없음 · 새 공지 5 · 초대 1",
        (f"읽기: 새 5 · 완료 3 · 일부 0 · 대기 2 · 제목만 0 · 큐 4(가장 오래 {opsdigest.QUEUE_AGE_WARN_H - 1}시간) · "
         f"못 읽고 만료 {opsdigest.EXPIRED_WARN - 1} · 다시 읽기 남음 10")]
    text, fine = _compose(expired=opsdigest.EXPIRED_WARN, oldest_h=0)
    assert not fine and text.startswith("⚠️") and f"못 읽고 만료 {opsdigest.EXPIRED_WARN}" in text
    text, fine = _compose(expired=0, oldest_h=opsdigest.QUEUE_AGE_WARN_H)  # a queue row a week old
    assert not fine and text.startswith("⚠️")
    assert (opsdigest.EXPIRED_WARN, opsdigest.QUEUE_AGE_WARN_H) == (3, 168)


def test_an_unread_page_queue_is_still_worth_a_look():
    b = {"off": [], "paused": [], "stale": 0, "new": 5,
         "read": {"done": 5, "partial": 0, "pending": 0, "title": 0, "expired": 0}}
    text, fine = opsdigest.compose("어제", b, dict.fromkeys(opsdigest.EXTRACT_METRICS, 0), {"waiting": 0, "dead": 0},
                                   {"period": 0, "total": 0}, {}, None)
    assert not fine and f"- 읽기 상태: {opsdigest.UNREAD}" in text


def test_reminder_quality_is_an_info_line_only_when_there_is_something():
    from kwcampus import opsdigest

    b = {"off": [], "paused": [], "stale": 0, "new": 4}
    quiet = dict.fromkeys(opsdigest.EXTRACT_METRICS, 0)
    text, fine = opsdigest.compose("어제", b, quiet, {"waiting": 0, "dead": 0}, {"period": 0, "total": 1}, {})
    assert fine and "알림 품질" not in text
    counts = {**quiet, "RemindSkippedUnsure": 2, "DeadlineKindDowngraded": 3, "FactsConflict": 1}
    text, fine = opsdigest.compose("어제", b, counts, {"waiting": 0, "dead": 0}, {"period": 0, "total": 1}, {})
    assert fine  # the safe side of a check: never a ⚠️ on its own
    assert text.splitlines()[-1] == ("알림 품질: 확신 부족으로 알림·마감됨 건너뜀 2 · 신청마감→기타 3 · "
                                     "본문에 없어 버린 날짜 0 · 날짜 엇갈림 1")
    text, fine = opsdigest.compose("어제", b, {**counts, "ExtractFail": 1}, {"waiting": 0, "dead": 0},
                                   {"period": 0, "total": 1}, {})
    assert not fine and "- 알림 품질: 확신 부족으로 알림·마감됨 건너뜀 2" in text
    assert {"RemindSkippedUnsure", "DeadlineKindDowngraded", "DeadlineUngrounded", "FactsConflict"} <= set(
        opsdigest.EXTRACT_METRICS)
