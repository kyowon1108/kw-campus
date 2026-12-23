"""2026-12 audit fixes: the device breaker and the per-invite in-flight cap on agent requests, boto3 timeouts
and per-container clients, the collector's swallowed errors and campus' empty parses as metrics, the
/초대회수 audit line, /privacy matching the code, the bridge instructions, and the build's commit on cold start.

Made-up ids only; no KLAS, school servers or AWS (moto)."""

import ast
import asyncio
import importlib.util
import json
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import test_bridge
from test_bridge import FakeDevice, oauth, register, tool
from test_fix3_bridge import _connected, _metric_names

from kwcampus import campus, collector, params
from kwcampus.bridge import app as bridge
from kwcampus.bridge import install, requestlog, store
from kwcampus.fetch import FetchResult

env = test_bridge.env


def _silent_pc(monkeypatch, sent: list):
    """The PC's socket is up but it never answers."""
    monkeypatch.setattr(bridge, "SNAPSHOT_WAIT_S", 0.3)
    monkeypatch.setattr(bridge, "_post_to_connection", lambda conn, message: sent.append(message) or True)


# --- 1. the device breaker ----------------------------------------------------------------------------

def _clock(monkeypatch):
    """store's clock, moved on by hand: `step(s)` lets s seconds pass."""
    now = [store._now()]
    monkeypatch.setattr(store, "_now", lambda: now[0])

    def step(seconds: int) -> None:
        now[0] += seconds
    return step


APART = bridge.BREAKER_WINDOW_S + 1  # two requests that did not wait at the same time


def test_two_timeouts_in_a_row_open_the_breaker_until_the_pc_answers(env, monkeypatch, capsys):
    c, device, token = _connected(env)
    answering = bridge._post_to_connection
    sent: list = []
    _silent_pc(monkeypatch, sent)
    step = _clock(monkeypatch)
    capsys.readouterr()
    for _ in range(store.BREAKER_FAILS):
        assert "제때 응답하지" in tool(c, token, "my_grades")["content"][0]["text"]
        step(APART)
    assert len(sent) == store.BREAKER_FAILS
    fast = tool(c, token, "my_grades")
    assert fast["isError"] and fast["content"][0]["text"].endswith(bridge._PC_BREAKER)
    assert "1분 안에" not in bridge._PC_BREAKER and "습니다" not in bridge._PC_BREAKER
    assert len(sent) == store.BREAKER_FAILS  # nothing went to the PC: no 22 s wait
    assert _metric_names(capsys.readouterr().out) == ["AgentOutcomeTimeout"] * store.BREAKER_FAILS + [
        "AgentOutcomeBreaker"]

    # still open for the same connection, even with a PC that would answer now
    monkeypatch.setattr(bridge, "_post_to_connection", answering)
    assert tool(c, token, "my_grades")["content"][0]["text"].endswith(bridge._PC_BREAKER)
    # BREAKER_OPEN_S after the last timeout one request goes through again; its answer closes the breaker
    step(store.BREAKER_OPEN_S)
    assert not tool(c, token, "my_grades")["isError"]
    assert store.get_breaker(env["table"], device.uid) is None


def test_timeouts_within_one_wait_count_once(env, monkeypatch):
    c, device, token = _connected(env)
    sent: list = []
    _silent_pc(monkeypatch, sent)
    step = _clock(monkeypatch)
    tool(c, token, "my_grades")
    step(bridge.BREAKER_WINDOW_S - 1)  # still within the first one's wait: the same silence
    tool(c, token, "my_grades")
    assert store.get_breaker(env["table"], device.uid)["fails"] == 1
    assert len(sent) == 2
    step(2)  # now more than one wait after the counted one
    tool(c, token, "my_grades")
    assert store.breaker_open(store.get_breaker(env["table"], device.uid), "conn-1")


def test_a_briefing_against_a_silent_pc_counts_once(env, monkeypatch):
    # today_briefing asks the PC for its snapshot and its deadline list at once: both time out together
    c, device, token = _connected(env)
    sent: list = []
    _silent_pc(monkeypatch, sent)
    _clock(monkeypatch)
    out = tool(c, token, "today_briefing")
    assert not out.get("isError") and len(sent) == 2
    assert out["structuredContent"]["incomplete"]["missing"] == ["classes", "new_course_posts",
                                                                 "due_today_or_tomorrow"]
    row = store.get_breaker(env["table"], device.uid)
    assert row["fails"] == 1 and not store.breaker_open(row, "conn-1")
    tool(c, token, "my_grades")  # so the next question still goes to the PC
    assert len(sent) == 3


def test_a_cancelled_wait_is_not_counted(env, monkeypatch):
    _, device, _ = _connected(env)
    sent: list = []
    _silent_pc(monkeypatch, sent)
    monkeypatch.setattr(bridge, "SNAPSHOT_WAIT_S", 5)

    async def cut_short():
        task = asyncio.ensure_future(bridge._agent_request(device.uid, {"type": "snapshot"}))
        while not sent:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(cut_short())
    assert store.get_breaker(env["table"], device.uid) is None


def test_a_new_connection_starts_with_the_breaker_closed(env, monkeypatch):
    c, device, token = _connected(env)
    sent: list = []
    _silent_pc(monkeypatch, sent)
    step = _clock(monkeypatch)
    for _ in range(store.BREAKER_FAILS + 1):
        tool(c, token, "my_grades")
        step(APART)
    assert len(sent) == store.BREAKER_FAILS
    store.remove_connection(env["table"], "conn-1")  # the PC woke up and connected again
    store.add_connection(env["table"], device.uid, "conn-2", 2)
    tool(c, token, "my_grades")
    assert len(sent) == store.BREAKER_FAILS + 1  # asked again over the new connection


def test_an_answer_in_between_resets_the_count(env, monkeypatch):
    c, device, token = _connected(env)
    answering = bridge._post_to_connection
    sent: list = []
    _silent_pc(monkeypatch, sent)
    step = _clock(monkeypatch)
    tool(c, token, "my_grades")
    assert store.get_breaker(env["table"], device.uid)["fails"] == 1
    step(APART)
    monkeypatch.setattr(bridge, "_post_to_connection", answering)
    env["answers"]["grades"] = {"error": "klas_error", "message": "KLAS 점검 중"}  # an answer all the same
    tool(c, token, "my_grades")
    assert store.get_breaker(env["table"], device.uid) is None
    _silent_pc(monkeypatch, sent)
    step(APART)
    tool(c, token, "my_grades")
    step(APART)
    tool(c, token, "my_grades")  # one timeout since the answer: not open yet, so asked again
    assert len(sent) == 3


def test_an_answer_clears_a_row_written_while_it_waited(env, monkeypatch):
    # no row when the request started; a parallel request's timeout wrote one before this answer came
    c, device, token = _connected(env)
    assert store.get_breaker(env["table"], device.uid) is None
    real_take = store.take_result

    def take(t, request_id, close=False):
        store.agent_timed_out(t, device.uid, "conn-1", bridge.BREAKER_WINDOW_S)
        return real_take(t, request_id, close=close)
    monkeypatch.setattr(store, "take_result", take)
    assert not tool(c, token, "my_grades")["isError"]
    assert store.get_breaker(env["table"], device.uid) is None
    store.agent_answered(env["table"], device.uid)  # no row: the conditional delete is a no-op


def test_a_timeout_long_after_the_last_one_counts_from_one(env, monkeypatch):
    t, uid = env["table"], "u_" + "a" * 22
    step = _clock(monkeypatch)
    window = bridge.BREAKER_WINDOW_S
    store.agent_timed_out(t, uid, "conn-1", window)
    step(window + 1)
    store.agent_timed_out(t, uid, "conn-1", window)
    assert store.breaker_open(store.get_breaker(t, uid), "conn-1")
    assert not store.breaker_open(store.get_breaker(t, uid), "conn-2")
    step(store.BREAKER_OPEN_S)
    assert not store.breaker_open(store.get_breaker(t, uid), "conn-1")
    store.agent_timed_out(t, uid, "conn-1", window)
    assert store.get_breaker(t, uid)["fails"] == 1
    store.agent_timed_out(t, uid, "conn-2", window)  # another connection: starts again too, even within the window
    assert (store.get_breaker(t, uid)["fails"], store.get_breaker(t, uid)["conn"]) == (1, "conn-2")
    assert int(store.get_breaker(t, uid)["ttl"]) <= store._now() + store.BREAKER_OPEN_S
    store.delete_device(t, uid)  # unlinking the PC takes its breaker row too
    assert store.get_breaker(t, uid) is None


# --- 1. the per-invite in-flight cap ---------------------------------------------------------------------

def test_pcs_of_one_invite_share_an_in_flight_cap(env, monkeypatch):
    c, first, token = _connected(env)
    t = env["table"]
    invite_hash = store.get_device(t, first.uid)["invite_hash"]
    second = register(c, FakeDevice())
    assert store.get_device(t, second.uid)["invite_hash"] == invite_hash  # the same invite
    store.add_connection(t, second.uid, "conn-9", 2)
    second_token = oauth(c, second)[1]["access_token"]

    assert bridge.MAX_INFLIGHT < bridge.MAX_INFLIGHT_PER_INVITE  # one PC alone never hits the invite's cap
    monkeypatch.setattr(bridge, "MAX_INFLIGHT_PER_INVITE", 1)
    assert store.open_request(t, store.invite_key(invite_hash), 1)  # the first PC's request is still open
    busy = tool(c, second_token, "my_grades")
    assert busy["isError"] and busy["content"][0]["text"].endswith(bridge._INVITE_BUSY)
    # the second PC's own slot went back
    assert t.get_item(Key={"PK": f"INFLIGHT#{second.uid}", "SK": "META"})["Item"]["n"] == 0
    store.close_request(t, store.invite_key(invite_hash))
    assert not tool(c, token, "my_grades")["isError"]
    assert t.get_item(Key={"PK": f"INFLIGHT#{store.invite_key(invite_hash)}", "SK": "META"})["Item"]["n"] == 0


# --- 3. boto3 clients: short timeouts, one per container ------------------------------------------------

def test_bridge_table_and_parameter_store_have_short_timeouts_and_are_made_once(aws):
    t = store.table()
    for client in (t.meta.client, params._client()):
        config = client.meta.config
        assert (config.connect_timeout, config.read_timeout) == (2, 5)
        # max_attempts=2 counts retries: botocore keeps it as 3 tries in all
        assert config.retries.get("total_max_attempts") == 3 and config.retries.get("mode") == "standard"
    assert store.table().meta.client is t.meta.client  # the same resource for this thread
    assert t.meta.client.meta.config.read_timeout == 5 and t.meta.client.meta.config.connect_timeout == 2
    other = []
    thread = threading.Thread(target=lambda: other.append(store.table().meta.client))
    thread.start()
    thread.join()
    assert other[0] is not t.meta.client  # boto3 resources aren't thread-safe: one per thread
    assert params._client() is params._client()
    assert params._client().meta.config.read_timeout == 5


def test_the_websocket_client_is_made_once_with_short_timeouts(monkeypatch):
    bridge._ws_client.cache_clear()
    monkeypatch.setattr(bridge, "WS_MGMT_URL", "https://example.execute-api.ap-northeast-2.amazonaws.com/prod")
    try:
        client = bridge._ws_client()
        assert bridge._ws_client() is client
        assert (client.meta.config.connect_timeout, client.meta.config.read_timeout) == (2, 5)
    finally:
        bridge._ws_client.cache_clear()


# --- 4. / 5. swallowed collector errors and empty campus pages count ------------------------------------

def test_swallowed_collector_errors_are_counted(aws, monkeypatch, capsys):
    from kwcampus import aicon, deptboards, smallboards, wixfeeds, wwwboards

    aws["ssm"].put_parameter(Name="/kw/collector/enabled", Value="true", Type="String")
    monkeypatch.setattr(collector, "run", lambda now, table, **kw: (_ for _ in ()).throw(RuntimeError("x")))
    for module in (aicon, deptboards, wixfeeds, smallboards):
        monkeypatch.setattr(module, "collect", lambda *a, **kw: {"status": "ok"})
    monkeypatch.setattr(wwwboards, "collect", lambda *a, **kw: (_ for _ in ()).throw(KeyError("y")))
    monkeypatch.setattr(collector.boto3, "resource", lambda name: type("R", (), {"Table": lambda self, n: aws["public"]})())
    capsys.readouterr()
    out = collector.handler({}, None)
    assert out["status"] == "error" and out["www"] == {"status": "error"}
    counted = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"CollectorCodeError"' in line]
    assert [c["CollectorCodeError"] for c in counted] == [1, 1]  # main_error and www_error
    assert counted[0]["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "KwCampus"


MONDAY = datetime(2026, 11, 2, 22, 30, tzinfo=UTC)  # Tue 07:30 KST


def _campus_metric(out: str) -> dict:
    return next(json.loads(line) for line in out.splitlines() if '"CampusFetched"' in line)


def test_campus_pages_that_parse_to_nothing_are_counted(aws, monkeypatch, capsys):
    aws["ssm"].put_parameter(Name="/kw/collector/enabled", Value="true", Type="String")
    monkeypatch.setattr(campus, "fetch_list_page", lambda url, form=None: FetchResult("<html>바뀐 화면</html>", None, 200))
    capsys.readouterr()
    out = campus.run(MONDAY, aws["public"], clock=lambda: MONDAY, sleep=lambda s: None, time_left=lambda: 999)
    assert out["cafeteria"] == "no_table"
    metric = _campus_metric(capsys.readouterr().out)
    assert metric["CampusParseEmpty"] == 1 + (out.get("calendar") == "no_events")
    assert {"Name": "CampusParseEmpty"} in metric["_aws"]["CloudWatchMetrics"][0]["Metrics"]


def test_a_blocked_or_fine_campus_run_counts_no_empty_parse(aws, monkeypatch, capsys):
    aws["ssm"].put_parameter(Name="/kw/collector/enabled", Value="true", Type="String")
    monkeypatch.setattr(campus, "fetch_list_page", lambda url, form=None: FetchResult(None, "http_403", 403))
    capsys.readouterr()
    campus.run(MONDAY, aws["public"], clock=lambda: MONDAY, sleep=lambda s: None)
    assert _campus_metric(capsys.readouterr().out)["CampusParseEmpty"] == 0  # a block is not a layout change


def _campus_run(aws, monkeypatch, capsys, now, pages):
    """One campus run whose www pages come from `pages` (menu, calendar by year); the metric it emitted."""
    monkeypatch.setattr(campus, "fetch_list_page", lambda url, form=None: FetchResult(
        pages["menu"] if "facility11" in url else pages[(form or {}).get("sy")], None, 200))
    capsys.readouterr()
    out = campus.run(now, aws["public"], clock=lambda: now, sleep=lambda s: None, time_left=lambda: 999)
    return out, _campus_metric(capsys.readouterr().out)["CampusParseEmpty"]


def test_an_empty_calendar_for_next_year_in_december_is_not_a_layout_change(aws, monkeypatch, capsys):
    aws["ssm"].put_parameter(Name="/kw/collector/enabled", Value="true", Type="String")
    december = datetime(2026, 11, 30, 22, 30, tzinfo=UTC)  # Tue 1 Dec 07:30 KST
    t = aws["public"]
    t.put_item(Item={"PK": "CAMPUS#cafeteria", "SK": "W#2026-11-30", "days": [
        {"date": "2026-11-30", "weekday": "월요일", "meals": [{"name": "학식", "menu": ["밥"]}]}]})
    t.put_item(Item={"PK": "CAMPUS#calendar", "SK": "Y#2026", "fetched_at": int(december.timestamp()),
                     "events": [{"start": "2026-12-01", "end": "2026-12-01", "title": "x"}]})
    empty = "<html><div class='schedule-this-yearlist'><ul class='list'></ul></div></html>"
    out, counted = _campus_run(aws, monkeypatch, capsys, december, {"2027": empty})
    assert out["calendar_next_year"] == "no_events" and counted == 0  # 2027 is often not published yet
    # this year's calendar parsing to nothing still counts, in December too
    t.delete_item(Key={"PK": "CAMPUS#calendar", "SK": "Y#2026"})
    out, counted = _campus_run(aws, monkeypatch, capsys, december + timedelta(days=1), {"2026": empty})
    assert out["calendar"] == "no_events" and counted == 1


@pytest.mark.parametrize(("now", "page", "counted"), [
    (MONDAY, "<html>바뀐 화면</html>", 1),  # a weekday, nothing says why: the layout changed
    (MONDAY, "<html><p>2026-11-02 ~ 2026-11-06</p><div>바뀐 화면</div></html>", 1),  # this week's dates
    (datetime(2026, 11, 6, 22, 30, tzinfo=UTC), "<html>바뀐 화면</html>", 0),  # Saturday: no menu expected
    (MONDAY, "<html><p>동계 방학 기간에는 학생식당을 운영하지 않습니다.</p></html>", 0),  # the page says closed
    (MONDAY, "<html><p>2026.10.26 ~ 2026.10.30</p></html>", 0),  # another week's page
])
def test_a_menu_page_without_a_table_counts_only_when_a_menu_is_expected(aws, monkeypatch, capsys, now, page, counted):
    aws["ssm"].put_parameter(Name="/kw/collector/enabled", Value="true", Type="String")
    year = str(now.astimezone(campus.KST).year)
    aws["public"].put_item(Item={"PK": "CAMPUS#calendar", "SK": f"Y#{year}", "fetched_at": int(now.timestamp()),
                                 "events": [{"start": "2026-11-02", "end": "2026-11-02", "title": "x"}]})
    out, metric = _campus_run(aws, monkeypatch, capsys, now, {"menu": page})
    assert metric == counted and out["cafeteria"] == ("no_table" if counted else "closed")


# --- 8. /privacy says what the code does ----------------------------------------------------------------

def _rows(page: str) -> dict[str, str]:
    return {re.sub(r"<[^>]+>", "", m[0]): re.sub(r"<[^>]+>", "", m[1])
            for m in re.findall(r"<tr><td>(.*?)</td><td>(.*?)</td></tr>", page)}


def test_privacy_names_the_request_log_reports_breaker_and_backups():
    page = install.privacy_page()
    rows = _rows(page)
    request_log = next(v for k, v in rows.items() if k.startswith("요청 기록"))
    key = next(k for k in rows if k.startswith("요청 기록"))
    for needed in ("메서드", "초대 토큰은 가림", "도구 이름", "응답 코드", "걸린 시간", "사용자·기기 ID", "쿼리", "도구에 넘긴 값"):
        assert needed in key, needed
    assert request_log == "2주"
    report = next(k for k in rows if k.startswith("제보"))
    assert "Discord 사용자 ID" in report and "운영 채널" in report
    assert next(v for k, v in rows.items() if k.startswith("제보")).startswith("운영 채널 메시지로 1년")
    breaker = next(v for k, v in rows.items() if k.startswith("기기별로 PC가 연달아 응답하지 않은"))
    assert breaker.startswith(f"{store.BREAKER_OPEN_S // 60}분")
    assert "초대 코드별" in next(k for k in rows if k.startswith("기기별·초대 코드별 요청 수"))
    assert "35일" in page and "기기·연결한 앱·초대 코드 기록에는 백업을 두지 않으며" in page
    assert "시행일: 2026년 12월 23일" in page and "2026-12-01" in page.split("<h3>9.")[1]


def test_privacy_section_4_puts_openai_first_and_claude_as_the_fallback():
    section = install.privacy_page().split("<h3>4.")[1].split("<h3>5.")[0]
    summary = next(li for li in section.split("<li>") if li.startswith("<b>공지 요약"))
    assert summary.index("OpenAI") < summary.index("Anthropic")
    assert "OpenAI를 쓸 수 없을 때만 Anthropic" in summary and "일부는 Anthropic" not in summary


# --- 9. bridge instructions ----------------------------------------------------------------------------

ANSWER_RULES = (
    "- 먼저 결론을 한두 줄로 말하고, 표는 비교할 때나 요청받았을 때만 쓰세요.",
    "- not_in_documents나 '자료에 없음'을 '없다'·'안 된다'로 바꾸지 마세요. 확인하지 못했다고 하고 contact_office를 알려 주세요.",
    "- school_guide 결과가 질문과 맞는지 먼저 확인하고, 맞지 않으면 쓰지 마세요.",
    "- 공지 알림을 물으면 디스코드 #알림-설정의 역할 버튼으로 받을 수 있다고 알려 주세요.",
)


def test_bridge_instructions_carry_the_answer_rules_word_for_word_with_kw_mcp():
    lines = bridge.INSTRUCTIONS.splitlines()
    for rule in ANSWER_RULES:
        assert rule in lines, rule
    tree = ast.parse(Path(importlib.util.find_spec("kw_mcp.server").origin).read_text(encoding="utf-8"))
    kw_mcp = next(ast.literal_eval(n.value) for n in tree.body
                  if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) == "INSTRUCTIONS")
    markers = ("먼저 결론을", "'자료에 없음'", "school_guide 결과가 질문과", "#알림-설정의 역할 버튼")
    for rule, marker in zip(ANSWER_RULES, markers, strict=True):  # where the extension has the rule: same words
        assert marker in rule
        theirs = [line for line in kw_mcp.splitlines() if marker in line]
        assert all(line == rule for line in theirs), (rule, theirs)


# --- 10. the build's commit on each cold start -------------------------------------------------------------

def test_the_first_request_of_an_instance_logs_the_build(env, capsys, monkeypatch, tmp_path):
    sha = tmp_path / "BUILD_SHA"
    sha.write_text("0123456789abcdef0123456789abcdef01234567\n")
    monkeypatch.setattr(requestlog, "_BUILD_FILE", sha)
    monkeypatch.setattr(requestlog, "_served", False)
    capsys.readouterr()
    env["client"].get("/.well-known/oauth-authorization-server")
    env["client"].get("/.well-known/oauth-authorization-server")
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if '"cold_start"' in x]
    assert lines == [{"event": "cold_start", "build": "0123456789abcdef0123456789abcdef01234567"}]
    monkeypatch.setattr(requestlog, "_BUILD_FILE", tmp_path / "missing")
    assert requestlog.build_sha() == "dev"


def test_build_sha_path_is_where_the_build_writes_it():
    assert requestlog._BUILD_FILE == Path(requestlog.__file__).resolve().parents[1] / "BUILD_SHA"
    assert requestlog._BUILD_FILE.parent.name == "kwcampus"
    script = (Path(__file__).parents[1] / "scripts" / "build_lambda.sh").read_text()
    assert '"$TMP/lambda/kwcampus/BUILD_SHA"' in script


@pytest.fixture(autouse=True)
def _fresh_invite_cache():
    bridge._INVITE_OF.clear()
    yield
    bridge._INVITE_OF.clear()
