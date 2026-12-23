"""D-3 / D-1 reminders (reminders.py and the sender's "remind" job), the summary line on new posts,
and the infrastructure for both and for the page runs."""

import json
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

from kwcampus import discord, discordapi, dispatcher, embeds, reminders

sys.path.insert(0, str(Path(__file__).parents[1] / "infra"))
from kw_campus_stack import KwCampusStack

KEY = {"PK": "SRC#kw-notice", "SK": "N#1001"}
AT = "2026-11-18T23:59:59+09:00"  # Wednesday, at the day's end
CHANNELS = {"scholarship": "111"}


def notice(**extra):
    return {**KEY, "source": "kw-notice", "post_id": "1001", "title": "2학기 장학생 선발 안내",
            "category_id": "registration-scholarship", "posted_date": "2026-11-06", "updated_date": "2026-11-06",
            "department": "학생복지팀", "pinned": False, "seed": False, "url": "https://www.kw.ac.kr/x",
            "extracted": {"deadlines": [{"kind": "행사", "at": "2026-11-12", "text": ""},
                                        {"kind": "신청마감", "at": AT, "text": "11.18.(수) 24:00까지"}],
                          "target": "재학생(소득 0~9구간)", "eligibility": [], "how_to_apply": "KLAS 장학조회",
                          "amount": "", "contact_office": "", "category_hint": "장학", "summary": "",
                          "sources_used": ["body"], "confidence": Decimal("0.9")}, **extra}


# --- when ---------------------------------------------------------------------------------------

def levels_on(day: date, deadline: date) -> list[int]:
    return reminders.due_levels((deadline - day).days, reminders.gap_to_next_run(day))


def test_each_level_goes_out_on_the_last_weekday_run_on_or_before_its_day():
    wed = date(2026, 11, 18)  # D-3 is a Sunday: Friday (D-5) is the last run before it, never Monday (late)
    assert levels_on(date(2026, 11, 13), wed) == [3]
    assert levels_on(date(2026, 11, 16), wed) == [] and levels_on(date(2026, 11, 17), wed) == [1]
    thu = date(2026, 11, 19)
    assert levels_on(date(2026, 11, 16), thu) == [3] and levels_on(date(2026, 11, 18), thu) == [1]
    tue = date(2026, 11, 17)  # D-3 is a Saturday: Friday says D-4; D-1 on Monday
    assert levels_on(date(2026, 11, 13), tue) == [3] and levels_on(date(2026, 11, 16), tue) == [1]
    mon = date(2026, 11, 16)  # D-3 Friday, D-1 Sunday: one reply on Friday
    assert levels_on(date(2026, 11, 13), mon) == [3, 1] and levels_on(date(2026, 11, 16), mon) == []


def test_jobs_only_for_announced_live_notices_with_an_application_deadline():
    sunday = date(2026, 11, 15)  # a manual run on Sunday (D-3): the next weekday run is Monday
    items = [notice(), notice(SK="N#2", removed=True), notice(SK="N#3", seed=True),
             notice(SK="N#4", category_id="faq"), notice(SK="N#5", ttl=1),
             notice(SK="N#6", extracted={"deadlines": [{"kind": "행사", "at": "2026-11-18", "text": ""}]})]
    jobs = reminders.jobs_for(items, sunday, now_ts=datetime(2026, 11, 15, tzinfo=UTC).timestamp())
    assert jobs == [{"action": "remind", "key": KEY, "channel": "scholarship", "levels": [3], "at": AT}]


def test_the_daily_job_queues_nothing_while_notifications_are_off(aws, monkeypatch):
    queue = aws["sqs"].create_queue(QueueName="kw-discord")["QueueUrl"]
    monkeypatch.setattr(reminders, "send_jobs", lambda sqs, jobs: sqs.send_message_batch(
        QueueUrl=queue, Entries=[{"Id": str(i), "MessageBody": json.dumps(j)} for i, j in enumerate(jobs)]))
    aws["public"].put_item(Item=notice())
    assert reminders.handler({}, None) == {"status": "notify_off"}
    aws["ssm"].put_parameter(Name="/kw/collector/notify", Value="true", Type="String")
    monkeypatch.setattr(reminders, "datetime", type("D", (), {"now": staticmethod(
        lambda tz=None: datetime(2026, 11, 15, 0, 0, tzinfo=UTC))}))
    assert reminders.handler({}, None) == {"status": "ok", "jobs": 1}
    body = json.loads(aws["sqs"].receive_message(QueueUrl=queue)["Messages"][0]["Body"])
    assert body == {"action": "remind", "key": KEY, "channel": "scholarship", "levels": [3], "at": AT}


# --- the reply ----------------------------------------------------------------------------------

class FakeDiscord:
    def __init__(self, gone=False, limited=False):
        self.calls, self.gone, self.limited = [], gone, limited

    def __call__(self, method, path, token, body=None, timeout=10):
        self.calls.append((method, path, body))
        if self.limited and method == "POST":
            raise discordapi.RateLimited("discord 429", 1.0)
        if method == "GET" and self.gone:
            raise discordapi.NotFound("discord 404 on GET")
        if method == "GET":
            return {"id": "500"} if "?" not in path else []
        return {"id": "900"}


def posted(aws, **extra):
    aws["public"].put_item(Item=notice(**extra))
    aws["delivery"].put_item(Item={"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship", "status": "sent",
                                   "channel_id": "111", "message_id": "500"})


JOB = {"action": "remind", "key": KEY, "channel": "scholarship", "levels": [3], "at": AT}
MONDAY = datetime(2026, 11, 15, 23, 30, tzinfo=UTC)  # Monday 08:30 KST: D-2


def run(aws, job, fake, when=MONDAY):
    return discord.handle_job(job, aws["public"], aws["delivery"], "t", CHANNELS, {}, send=fake, now=when)


def test_a_reminder_is_one_quiet_reply_per_level(aws):
    posted(aws)
    fake = FakeDiscord()
    assert run(aws, JOB, fake) == "reminded"
    method, path, body = fake.calls[-1]
    assert (method, path) == ("POST", "/channels/111/messages")
    assert body["content"] == "⏰ 신청 마감 D-2 · 11/18(수) 24:00까지"
    assert body["allowed_mentions"] == {"parse": [], "replied_user": False}
    assert body["message_reference"] == {"message_id": "500", "channel_id": "111", "fail_if_not_exists": True}
    record = aws["delivery"].get_item(Key={"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"})["Item"]
    assert record["remind_d3"] == "sent" and record["remind_d3_id"] == "900"
    assert run(aws, JOB, fake) == "already_reminded"  # an SQS redelivery or a second run
    assert run(aws, {**JOB, "levels": [1]}, fake, MONDAY + timedelta(days=1)) == "reminded"
    assert fake.calls[-1][2]["content"] == "⏰ 신청 마감 D-1 · 11/18(수) 24:00까지"
    assert discord.render_reminder("2026-11-18T18:00:00+09:00", MONDAY) == "⏰ 신청 마감 D-2 · 11/18(수) 18:00까지"
    assert discord.render_reminder("2026-11-16", MONDAY) == "⏰ 신청 마감 D-day · 11/16(월)까지"


def test_no_reminder_for_a_gone_message_a_removed_notice_or_a_changed_deadline(aws):
    posted(aws)
    assert run(aws, JOB, FakeDiscord(gone=True)) == "message_gone"
    record = aws["delivery"].get_item(Key={"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"})["Item"]
    assert record["remind_d3"] == "gone"
    assert run(aws, JOB, FakeDiscord()) == "already_reminded"  # never tried again
    assert run(aws, {**JOB, "levels": [1], "at": "2026-11-19"}, FakeDiscord()) == "deadline_changed"
    aws["public"].update_item(Key=KEY, UpdateExpression="SET removed = :t", ExpressionAttributeValues={":t": True})
    assert run(aws, {**JOB, "levels": [1]}, FakeDiscord()) == "removed"
    aws["delivery"].delete_item(Key={"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"})
    aws["public"].put_item(Item=notice())
    assert run(aws, {**JOB, "levels": [1]}, FakeDiscord()) == "nothing_to_remind"  # never announced


def test_a_429_frees_the_reminder_for_the_retry(aws):
    posted(aws)
    try:
        run(aws, JOB, FakeDiscord(limited=True))
        raise AssertionError("expected a 429")
    except discordapi.RateLimited:
        pass
    record = aws["delivery"].get_item(Key={"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"})["Item"]
    assert record["remind_d3"] == "claimed" and int(record["remind_d3_at"]) == 0
    assert run(aws, JOB, FakeDiscord()) == "reminded"


# --- what a new post shows of the facts --------------------------------------------------------------

POST_AT = datetime(2026, 11, 10, 1, 0, tzinfo=UTC)


def embed_of(item):
    return embeds.render(item, [], POST_AT)["embeds"][0]


def test_a_new_post_shows_target_how_and_deadline_when_the_facts_are_there_and_sure():
    embed = embed_of(notice())
    assert embed["title"] == "2학기 장학생 선발 안내"
    assert embed["description"] == "대상: 재학생\\(소득 0\\~9구간\\)\n신청: KLAS 장학조회"
    assert embed["fields"][-1] == {"name": "마감", "value": "11/18(수) 24:00", "inline": True}
    only_date = notice(extracted={"deadlines": [{"kind": "신청마감", "at": "2026-11-18", "text": ""}],
                                  "confidence": Decimal("0.8")})
    assert "description" not in embed_of(only_date) and embed_of(only_date)["fields"][-1]["value"] == "11/18(수)"
    assert embeds.shown_facts(only_date, POST_AT.date()) == {"target": "", "how": "", "deadline": "2026-11-18",
                                                                 "kind": "신청마감"}


def test_no_facts_without_them_when_unsure_or_for_a_title_that_may_name_someone():
    plain = embed_of({k: v for k, v in notice().items() if k != "extracted"})
    assert "description" not in plain and [f["name"] for f in plain["fields"]] == ["부서", "게시일"]
    unsure = embed_of(notice(extracted={**notice()["extracted"], "confidence": Decimal("0.5")}))
    assert "description" not in unsure and "마감" not in [f["name"] for f in unsure["fields"]]
    empty = notice(extracted={"deadlines": [{"kind": "신청마감", "at": "2026-11-01", "text": ""}], "target": "",
                              "how_to_apply": "", "confidence": Decimal("0.95")})  # its only deadline has passed
    assert embeds.shown_facts(empty, POST_AT.date()) is None
    assert embeds.shown_facts(notice(title="[수상] 홍*동 학생 장학금 수상"), POST_AT.date()) is None


# --- 마감됨: the deadline passed -----------------------------------------------------------------------

def test_close_jobs_go_out_for_7_days_after_the_last_deadline():
    late = notice(SK="N#late", extracted={**notice()["extracted"], "deadlines": [
        {"kind": "신청마감", "at": AT}, {"kind": "신청마감", "at": "2026-11-20"}]})
    closing = lambda day: [j for j in reminders.jobs_for([notice(), late], day, now_ts=0) if j["action"] == "close"]
    first = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    later = {"action": "close", "key": {**KEY, "SK": "N#late"}, "channel": "scholarship", "at": "2026-11-20"}
    assert closing(date(2026, 11, 18)) == []  # D-day: still open
    assert closing(date(2026, 11, 19)) == [first]  # the later one (Friday 11/20) is N#late's last
    assert closing(date(2026, 11, 23)) == [first, later]  # a missed run is made up: the sender dedupes
    assert closing(date(2026, 11, 25)) == [first, later]  # 7 days after AT
    assert closing(date(2026, 11, 26)) == [later] and closing(date(2026, 11, 27)) == [later]
    assert closing(date(2026, 11, 30)) == []  # past the lookback


def test_a_deadline_missed_by_a_failed_run_is_closed_next_run_and_repeats_dont_patch(aws):
    """Thursday's run (the first after AT) failed: Friday's still closes it; later runs' jobs change nothing."""
    posted(aws)
    fake = FakeDiscord()
    friday, monday = date(2026, 11, 20), date(2026, 11, 23)
    (job,) = [j for j in reminders.jobs_for([notice()], friday, now_ts=0) if j["action"] == "close"]
    assert run(aws, job, fake, datetime(2026, 11, 19, 23, 30, tzinfo=UTC)) == "closed"
    assert [m for m, _, _ in fake.calls] == ["PATCH"]
    (again,) = [j for j in reminders.jobs_for([notice()], monday, now_ts=0) if j["action"] == "close"]
    assert again == job
    assert run(aws, again, fake, datetime(2026, 11, 22, 23, 30, tzinfo=UTC)) == "already_closed"
    assert [m for m, _, _ in fake.calls] == ["PATCH"]  # no second PATCH


def test_the_sender_greys_the_embed_once_and_a_later_deadline_lifts_it(aws):
    posted(aws)
    close = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    after = datetime(2026, 11, 18, 23, 30, tzinfo=UTC)  # Thursday 08:30 KST
    fake = FakeDiscord()
    assert run(aws, close, fake, after) == "closed"
    method, path, body = fake.calls[-1]
    assert (method, path) == ("PATCH", "/channels/111/messages/500")
    assert body["embeds"][0]["color"] == embeds.CLOSED_COLOR and body["flags"] == 0
    assert body["embeds"][0]["footer"]["text"] == "등록/장학 · 광운대 공지 · 마감됨"
    assert body["allowed_mentions"] == {"parse": []} and body["content"] == ""
    assert run(aws, close, fake, after) == "already_closed" and len(fake.calls) == 1
    # a quiet edit later keeps it grey ...
    edit = {"action": "edit", "key": KEY, "channel": "scholarship", "changed": ["updated_date"], "quiet": True}
    run(aws, edit, fake, after)
    assert fake.calls[-1][2]["embeds"][0]["color"] == embeds.CLOSED_COLOR
    # ... until the school extends the deadline
    aws["public"].put_item(Item=notice(extracted={**notice()["extracted"], "deadlines": [
        {"kind": "신청마감", "at": "2026-11-25", "text": ""}]}))
    run(aws, edit, fake, after)
    assert fake.calls[-1][2]["embeds"][0]["color"] == embeds.COLORS["scholarship"]
    assert "마감됨" not in fake.calls[-1][2]["embeds"][0]["footer"]["text"]
    assert run(aws, {**close, "key": {**KEY, "SK": "N#x"}}, fake, after) == "gone"


def test_a_deadline_set_again_after_closing_greys_the_message_again_when_it_passes(aws):
    """Closed for one 신청마감, lifted by a new one, closed again when that one passes (not "already_closed")."""
    posted(aws)
    key = {"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"}
    fake = FakeDiscord()
    close = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    assert run(aws, close, fake, datetime(2026, 11, 18, 23, 30, tzinfo=UTC)) == "closed"
    record = aws["delivery"].get_item(Key=key)["Item"]
    assert (record["closed_on"], record["closed_at"]) == ("2026-11-19", AT)
    later = "2026-11-25T23:59:59+09:00"
    aws["public"].put_item(Item=notice(extracted={**notice()["extracted"], "deadlines": [
        {"kind": "신청마감", "at": later, "text": ""}]}))
    edit = {"action": "edit", "key": KEY, "channel": "scholarship", "changed": ["updated_date"], "quiet": True}
    assert run(aws, edit, fake, datetime(2026, 11, 20, 1, 0, tzinfo=UTC)) == "edited_quietly"
    assert fake.calls[-1][2]["embeds"][0]["color"] == embeds.COLORS["scholarship"]
    record = aws["delivery"].get_item(Key=key)["Item"]
    assert "closed_on" not in record and "closed_at" not in record  # the lifted grey is forgotten
    again = {**close, "at": later}
    after = datetime(2026, 11, 25, 23, 30, tzinfo=UTC)
    assert run(aws, again, fake, after) == "closed"
    assert fake.calls[-1][2]["embeds"][0]["color"] == embeds.CLOSED_COLOR
    assert run(aws, again, fake, after) == "already_closed"
    # a record closed before closed_at existed, its grey since lifted: the next deadline's close still goes out
    aws["delivery"].update_item(Key=key, UpdateExpression="SET closed_on = :d REMOVE closed_at",
                                ExpressionAttributeValues={":d": "2026-11-19"})
    assert run(aws, again, fake, after) == "closed"


def test_a_close_job_for_an_extended_deadline_does_nothing(aws):
    posted(aws, extracted={**notice()["extracted"], "deadlines": [{"kind": "신청마감", "at": "2026-11-25"}]})
    close = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    fake = FakeDiscord()
    assert run(aws, close, fake, datetime(2026, 11, 18, 23, 30, tzinfo=UTC)) == "deadline_changed"
    assert fake.calls == []


def test_an_extended_deadline_ungreys_a_closed_message_of_any_age():
    """The dispatcher queues the fill-in for a 마감됨 notice whose 신청마감 is ahead again, past FILL_WINDOW."""
    from test_delivery import stream

    today = date(2026, 12, 1)  # 25 days after the notice's date: past FILL_WINDOW
    passed = notice()
    extended = notice(extracted={**notice()["extracted"], "deadlines": [{"kind": "신청마감", "at": "2026-12-10"}]})
    fill = {"action": "edit", "key": KEY, "channel": "scholarship", "changed": ["extracted"], "quiet": True}
    assert dispatcher.jobs_for([stream("MODIFY", extended, old=passed)], today) == [fill]
    # an old notice whose facts changed otherwise, or whose new deadline has passed too: still too old
    retargeted = notice(extracted={**notice()["extracted"], "target": "대학원생"})
    assert dispatcher.jobs_for([stream("MODIFY", retargeted, old=passed)], today) == []
    moved = notice(extracted={**notice()["extracted"], "deadlines": [{"kind": "신청마감", "at": "2026-11-20"}]})
    assert dispatcher.jobs_for([stream("MODIFY", moved, old=passed)], today) == []
    # facts read for the first time long after the post (no 신청마감 before): still too old
    bare = notice(extracted=None)
    assert dispatcher.jobs_for([stream("MODIFY", extended, old=bare)], today) == []


def test_the_sender_lets_an_old_fill_in_through_to_ungrey_a_message(aws):
    posted(aws)  # message 500: years old, past FILL_WINDOW
    key = {"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"}
    fake = FakeDiscord()
    fill = {"action": "edit", "key": KEY, "channel": "scholarship", "changed": ["extracted"], "quiet": True}
    after = datetime(2026, 11, 18, 23, 30, tzinfo=UTC)
    assert run(aws, fill, fake, after) == "fill_too_old"  # not closed: stays as it is
    assert run(aws, {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}, fake, after) == "closed"
    assert run(aws, fill, fake, after) == "fill_too_old"  # closed, and no 신청마감 ahead: stays grey
    aws["public"].put_item(Item=notice(extracted={**notice()["extracted"], "deadlines": [
        {"kind": "신청마감", "at": "2026-12-10", "text": ""}]}))
    later = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    assert run(aws, fill, fake, later) == "edited_quietly"
    embed = fake.calls[-1][2]["embeds"][0]
    assert embed["color"] == embeds.COLORS["scholarship"] and "마감됨" not in embed["footer"]["text"]
    assert not {"closed_on", "closed_at", "closing_at"} & set(aws["delivery"].get_item(Key=key)["Item"])
    calls = len(fake.calls)
    assert run(aws, fill, fake, later) == "fill_too_old"  # un-greyed: back to the window rule
    assert len(fake.calls) == calls
    remind = {"action": "remind", "key": KEY, "channel": "scholarship", "levels": [3], "at": "2026-12-10"}
    assert run(aws, remind, fake, datetime(2026, 12, 7, 0, 0, tzinfo=UTC)) == "reminded"


def test_a_close_that_lands_inside_an_edit_keeps_the_grey(aws):
    """The edit read the record before the close, the close PATCHes and marks, then the edit's PATCH lands:
    reading the record back, the edit patches the grey again."""
    posted(aws)
    key = {"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"}
    after = datetime(2026, 11, 18, 23, 30, tzinfo=UTC)
    close = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    edit = {"action": "edit", "key": KEY, "channel": "scholarship", "changed": ["updated_date"], "quiet": True}
    fake = FakeDiscord()
    patches = []

    def send(method, path, token, body=None, timeout=10):
        if method == "PATCH" and not patches:
            patches.append("close")
            assert run(aws, close, fake, after) == "closed"  # the whole close, before this PATCH lands
        if method == "PATCH":
            patches.append(body["embeds"][0]["color"])
        return fake(method, path, token, body, timeout)

    assert run(aws, edit, send, after) == "edited_quietly"
    assert patches == ["close", embeds.COLORS["scholarship"], embeds.CLOSED_COLOR]
    assert fake.calls[-1][2]["embeds"][0]["color"] == embeds.CLOSED_COLOR  # the last PATCH is grey
    record = aws["delivery"].get_item(Key=key)["Item"]
    assert (record["closed_on"], record["closed_at"]) == ("2026-11-19", AT) and "closing_at" not in record


def test_a_close_marks_itself_under_way_before_its_patch_and_an_edit_sees_it(aws):
    """closing_at goes on before the close's PATCH: an edit whose PATCH lands between that mark and the
    close's own PATCH reads it back and stays grey; a close that died after the mark is not "already_closed"."""
    posted(aws)
    key = {"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"}
    after = datetime(2026, 11, 18, 23, 30, tzinfo=UTC)
    close = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    seen = []

    def watch(method, path, token, body=None, timeout=10):
        if method == "PATCH":
            item = aws["delivery"].get_item(Key=key)["Item"]
            seen.append((item.get("closing_at"), item.get("closed_on")))
        return FakeDiscord()(method, path, token, body, timeout)

    assert run(aws, close, watch, after) == "closed"
    assert seen == [(AT, None)]

    # the close died after its mark: an edit that read the record before it (no states) PATCHes, reads back
    aws["delivery"].update_item(Key=key, UpdateExpression="SET closing_at = :at REMOVE closed_on, closed_at",
                                ExpressionAttributeValues={":at": AT})
    stale = aws["delivery"].get_item(Key=key)["Item"]
    stale.pop("closing_at")
    fake = FakeDiscord()
    discord._rewrite(notice(), stale, [], after, "t", fake, None, False, recheck=(aws["delivery"], key))
    assert [b["embeds"][0]["color"] for m, _, b in fake.calls] == [embeds.COLORS["scholarship"], embeds.CLOSED_COLOR]
    # an edit reading the pending close renders grey at once, and the close's retry still goes out
    edit = {"action": "edit", "key": KEY, "channel": "scholarship", "changed": ["updated_date"], "quiet": True}
    fake = FakeDiscord()
    assert run(aws, edit, fake, after) == "edited_quietly"
    assert [b["embeds"][0]["color"] for m, _, b in fake.calls] == [embeds.CLOSED_COLOR]
    assert run(aws, close, fake, after) == "closed"
    assert run(aws, close, fake, after) == "already_closed"


# --- infrastructure -------------------------------------------------------------------------------

def template(tmp_path) -> Template:
    (tmp_path / "placeholder.py").write_text("")
    stack = KwCampusStack(cdk.App(), "Test", asset_path=str(tmp_path), env=cdk.Environment(region="ap-northeast-2"))
    return Template.from_stack(stack)


def test_reminders_run_weekday_mornings_with_only_what_they_need(tmp_path):
    t = template(tmp_path)
    t.has_resource_properties("AWS::Lambda::Function", {
        "FunctionName": "kw-reminders", "Handler": "kwcampus.reminders.handler",
        "Environment": {"Variables": Match.object_like({"KW_DISCORD_QUEUE_URL": Match.any_value()})}})
    t.has_resource_properties("AWS::Scheduler::Schedule", {
        "Name": "kw-remind-tick", "ScheduleExpression": "cron(30 8 ? * MON-FRI *)",
        "ScheduleExpressionTimezone": "Asia/Seoul", "Target": {"RetryPolicy": {"MaximumRetryAttempts": 1}}})
    policy = str(next(p for n, p in t.find_resources("AWS::IAM::Policy").items() if n.startswith("RemindersServiceRole")))
    assert "/kw/collector/notify" in policy and "sqs:SendMessage" in policy and "dynamodb:Query" in policy
    assert "/kw/discord" not in policy and "PutItem" not in policy and "Delivery" not in policy
    alarms = {a["Properties"]["AlarmName"] for a in t.find_resources("AWS::CloudWatch::Alarm").values()}
    assert "kw-reminders-errors" in alarms


def test_page_runs_and_extraction_alarms(tmp_path):
    t = template(tmp_path)
    t.has_resource_properties("AWS::Scheduler::Schedule", {
        "Name": "kw-collector-pages", "ScheduleExpression": "cron(10/20 9-18 ? * MON-FRI *)",
        "Target": Match.object_like({"Input": '{"phase": "pages"}'})})
    for name in ("kw-collector-tick", "kw-collector-evening"):  # the list runs carry no input
        schedule = next(s["Properties"] for s in t.find_resources("AWS::Scheduler::Schedule").values()
                        if s["Properties"]["Name"] == name)
        assert "Input" not in schedule["Target"]
    alarms = {a["Properties"]["AlarmName"]: a["Properties"] for a in t.find_resources("AWS::CloudWatch::Alarm").values()}
    assert alarms["kw-collector-extract-failed"]["MetricName"] == "ExtractFail"
    assert alarms["kw-collector-extract-auth"]["MetricName"] == "ExtractAuthFail"
    assert alarms["kw-collector-extract-auth"]["Threshold"] == 1
    assert "AlarmActions" not in alarms["kw-collector-extract-auth"]  # the morning digest only, no mail each day
    collector = str(next(p for n, p in t.find_resources("AWS::IAM::Policy").items() if n.startswith("CollectorServiceRole")))
    assert "bedrock" not in collector and "/kw/collector/*" in collector  # the API keys live under /kw/collector
    assert "bedrock" not in json.dumps(t.to_json())


# --- the embed's confidence floor: no reminder, no 마감됨 from facts it wouldn't show -----------------------

def test_facts_under_the_embeds_floor_get_no_reminder_and_no_close(aws, capsys):
    unsure = {**notice()["extracted"], "confidence": Decimal("0.6")}  # 0.6: shown_facts hides it (0.7)
    split = {**notice()["extracted"], "conflict": ["신청마감"]}  # two reads dated the 신청마감 differently
    assert embeds.shown_facts(notice(extracted=unsure), POST_AT.date()) is None
    assert embeds.shown_facts(notice(extracted=split), POST_AT.date())["deadline"] == "2026-11-12"  # not AT
    sunday, thursday = date(2026, 11, 15), date(2026, 11, 19)  # D-3, and the day after AT
    assert [j["action"] for j in reminders.jobs_for([notice()], sunday, now_ts=0)] == ["remind"]
    assert [j["action"] for j in reminders.jobs_for([notice()], thursday, now_ts=0)] == ["close"]
    capsys.readouterr()
    for facts in (unsure, split):
        assert reminders.jobs_for([notice(extracted=facts)], sunday, now_ts=0) == []
        assert reminders.jobs_for([notice(extracted=facts)], thursday, now_ts=0) == []
    assert capsys.readouterr().out.count('"RemindSkippedUnsure": 1') == 4

    # the sender checks again: the facts were re-read as unsure after the job was made
    posted(aws, extracted=unsure)
    fake = FakeDiscord()
    assert run(aws, JOB, fake) == "unsure"
    close = {"action": "close", "key": KEY, "channel": "scholarship", "at": AT}
    assert run(aws, close, fake, datetime(2026, 11, 18, 23, 30, tzinfo=UTC)) == "unsure"
    assert fake.calls == []
    record = aws["delivery"].get_item(Key={"PK": "SRC#kw-notice|N#1001", "SK": "CH#scholarship"})["Item"]
    assert "remind_d3" not in record and "closing_at" not in record and "closed_on" not in record


def test_a_poster_only_deadline_is_shown_and_reminded_and_a_conflict_skips_only_its_kind():
    poster = {**notice()["extracted"], "sources_used": ["images"],
              "deadlines": [{"kind": "신청마감", "at": AT, "text": "", "from_image": True}]}
    assert embeds.shown_facts(notice(extracted=poster), POST_AT.date())["deadline"] == AT
    assert [j["action"] for j in reminders.jobs_for([notice(extracted=poster)], date(2026, 11, 15), now_ts=0)] == [
        "remind"]
    # two reads dated the 서류마감 differently: the 신청마감 is still shown and reminded of
    split = {**notice()["extracted"], "conflict": ["서류마감"],
             "deadlines": [*notice()["extracted"]["deadlines"], {"kind": "서류마감", "at": "2026-11-16", "text": ""},
                           {"kind": "서류마감", "at": "2026-11-17", "text": ""}]}
    assert embeds.shown_facts(notice(extracted=split), POST_AT.date())["deadline"] == AT
    assert [j["action"] for j in reminders.jobs_for([notice(extracted=split)], date(2026, 11, 15), now_ts=0)] == [
        "remind"]
