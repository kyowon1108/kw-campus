"""The bridge's per-request log line and its deadline (bridge/requestlog.py wrap), and agent waits that end before it."""

import asyncio
import json
import threading
import time

import pytest
import test_bridge
from test_bridge import INVITE, FakeDevice, mcp_call, oauth, register

from kwcampus.bridge import app as bridge
from kwcampus.bridge import requestlog, store

env = test_bridge.env  # the bridge app, its kw-bridge table and kw-public, under moto


def events(out: str, name: str) -> list[dict]:
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return [line for line in lines if line.get("event") == name]


def metric_names(out: str) -> list[str]:
    return [m["Name"] for line in out.splitlines() if line.startswith("{") and '"_aws"' in line
            for m in json.loads(line)["_aws"]["CloudWatchMetrics"][0]["Metrics"]]


def connected_token(env):
    c, device = env["client"], FakeDevice()
    register(c, device)
    store.add_connection(env["table"], device.uid, "conn-1", version=bridge.AGENT_1_0_VERSION)
    return oauth(c, device)[1]["access_token"]


@pytest.fixture
def quick_deadline(monkeypatch):
    monkeypatch.setattr(requestlog, "REQUEST_DEADLINE_S", 0.4)
    monkeypatch.setattr(requestlog, "SLOW_LOG_S", 0.15)
    monkeypatch.setattr(requestlog, "WATCHDOG_GRACE_S", 0.05)


WELL_KNOWN = "/.well-known/oauth-authorization-server"


def test_one_line_per_request_without_query_string(env, capsys, monkeypatch):
    c = env["client"]
    monkeypatch.setattr(requestlog, "_served", False)
    capsys.readouterr()
    assert c.get(f"{WELL_KNOWN}?code=query-secret-1&q=%EA%B2%80%EC%83%89").status_code == 200
    assert c.get("/mcp").status_code == 405
    out = capsys.readouterr().out
    first, second = events(out, "http")
    assert set(first) == {"event", "m", "p", "s", "ms", "cold"}
    assert first["m"] == "GET" and first["p"] == WELL_KNOWN and first["s"] == 200 and first["cold"] is True
    assert isinstance(first["ms"], int) and first["ms"] >= 0
    assert second["p"] == "/mcp" and second["s"] == 405 and second["cold"] is False
    assert "query-secret-1" not in out and "code=" not in out and "검색" not in out


def test_the_adapters_readiness_check_is_no_request(env, capsys, monkeypatch):
    """Lambda Web Adapter's GET /healthz: answered, but no log line, and the first real request stays cold."""
    c = env["client"]
    monkeypatch.setattr(requestlog, "_served", False)
    capsys.readouterr()
    assert c.get("/healthz").status_code == 200 and c.get("/healthz").text == "ok"
    assert not events(capsys.readouterr().out, "http")
    c.get(WELL_KNOWN)
    (line,) = events(capsys.readouterr().out, "http")
    assert line["p"] == WELL_KNOWN and line["cold"] is True


def test_long_paths_are_cut(env, capsys):
    capsys.readouterr()
    env["client"].get("/oauth/" + "x" * 200)
    (line,) = events(capsys.readouterr().out, "http")
    assert line["p"] == ("/oauth/" + "x" * 200)[:80]


def test_mcp_lines_name_the_method_and_tool_but_never_arguments(env, capsys):
    c = env["client"]
    token = connected_token(env)
    capsys.readouterr()
    listed = mcp_call(c, token, "tools/list")
    assert listed.status_code == 200 and listed.json()["result"]["tools"]
    called = mcp_call(c, token, "tools/call", {"name": "my_syllabus", "arguments": {"course": "argument-secret-7"}})
    # the body reached the MCP app intact: the (echoing) agent got the argument
    assert called.json()["result"]["structuredContent"]["course"] == "argument-secret-7"
    out = capsys.readouterr().out
    listed_line, called_line = events(out, "http")
    assert listed_line == {**listed_line, "m": "POST", "p": "/mcp", "rpc": "tools/list", "s": 200}
    assert "tool" not in listed_line
    assert called_line == {**called_line, "rpc": "tools/call", "tool": "my_syllabus", "s": 200}
    assert set(called_line) == {"event", "m", "p", "rpc", "tool", "s", "ms", "cold", "agent"}  # agent: its outcome code
    assert "argument-secret-7" not in out and token not in out


def test_unreadable_mcp_bodies_log_a_question_mark(env, capsys):
    c = env["client"]
    capsys.readouterr()
    c.post("/mcp", content=b"{not json", headers={"Content-Type": "application/json"})
    c.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "pad": "x" * (70 * 1024)})
    c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "not a name!"}})
    lines = events(capsys.readouterr().out, "http")
    assert [line["rpc"] for line in lines] == ["?", "?", "?", "tools/call"]
    assert "tool" not in lines[3]


def test_public_api_path_hides_the_invite_token(env, capsys):
    c = env["client"]
    capsys.readouterr()
    assert c.get(f"/c/{INVITE}/api/notices?q=search-text-3").status_code == 200
    assert c.post(f"/c/{INVITE}/mcp", json={}).status_code == 404
    out = capsys.readouterr().out
    api, public_mcp = events(out, "http")
    assert api["p"] == "/c/*/api/notices" and api["s"] == 200
    assert public_mcp["p"] == "/c/*/mcp" and public_mcp["s"] == 404 and "rpc" not in public_mcp
    assert INVITE not in out and "search-text-3" not in out


def test_body_is_replayed_intact_in_chunks():
    body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                       "params": {"name": "my_grades", "arguments": {"x": "y" * 100_000}}}).encode()
    chunks = [body[i:i + 4096] for i in range(0, len(body), 4096)]
    messages = [{"type": "http.request", "body": ch, "more_body": i < len(chunks) - 1} for i, ch in enumerate(chunks)]

    async def run():
        queue = list(messages)

        async def receive():
            return queue.pop(0)

        replay, rpc, tool, rpc_id = await requestlog._peek_rpc(receive)
        got = []
        while True:
            m = await replay()
            got.append(m.get("body", b""))
            if not m.get("more_body"):
                break
        return b"".join(got), rpc, tool, rpc_id

    data, rpc, tool, rpc_id = asyncio.run(run())
    assert data == body and (rpc, tool, rpc_id) == ("?", None, None)  # over 64 KB: passed on unread

    small = [{"type": "http.request", "body": b'{"jsonrpc":"2.0","id":"a1","method":"tools/call",', "more_body": True},
             {"type": "http.request", "body": b'"params":{"name":"my_grades"}}', "more_body": False}]

    async def run_small():
        queue = list(small)

        async def receive():
            return queue.pop(0)

        replay, *rest = await requestlog._peek_rpc(receive)
        return [await replay(), await replay()], rest

    replayed, rest = asyncio.run(run_small())
    assert replayed == small and rest == ["tools/call", "my_grades", "a1"]


def test_a_stuck_public_api_request_is_cut_at_the_deadline(env, capsys, monkeypatch, quick_deadline):
    async def stuck_public_api(scope, receive, send):
        await asyncio.sleep(5)

    monkeypatch.setattr(bridge, "_public_api", stuck_public_api)
    capsys.readouterr()
    started = time.monotonic()
    r = env["client"].get(f"/c/{INVITE}/api/notices")
    assert time.monotonic() - started < 2
    assert r.status_code == 504 and r.json() == {"error": "timeout"}
    out = capsys.readouterr().out
    (slow,) = events(out, "http_slow")
    assert slow["p"] == "/c/*/api/notices" and "stuck_public_api" in slow["where"] and "blocked" not in slow
    assert slow["where"].startswith("asyncio/tasks.py:sleep:")  # innermost first
    (line,) = events(out, "http")
    assert line["s"] == 504 and line["timeout"] is True and line["ms"] >= 400
    assert INVITE not in out
    assert metric_names(out) == ["BridgeDeadline"]  # alarm kw-bridge-deadline


def test_a_stuck_tool_call_gets_a_json_rpc_error_naming_where_it_waited(env, capsys, monkeypatch, quick_deadline):
    c = env["client"]
    token = connected_token(env)

    async def stuck_agent(uid, payload, need_version=1):
        await asyncio.sleep(5)

    monkeypatch.setattr(bridge, "_agent_request", stuck_agent)
    capsys.readouterr()
    r = mcp_call(c, token, "tools/call", {"name": "my_syllabus", "arguments": {"course": "argument-secret-8"}})
    assert r.json() == {"jsonrpc": "2.0", "id": 1,
                        "error": {"code": -32001, "message": "서버 응답이 늦어 중단했어요. 잠시 뒤 다시 시도해 주세요."}}
    out = capsys.readouterr().out
    (slow,) = events(out, "http_slow")
    assert slow["rpc"] == "tools/call" and slow["tool"] == "my_syllabus"
    assert "stuck_agent" in slow["where"]  # the tool runs in the MCP server's task, found by the request context
    (line,) = events(out, "http")
    assert line["timeout"] is True and line["tool"] == "my_syllabus"
    assert "argument-secret-8" not in out and token not in out


def test_a_blocking_call_is_found_by_the_watchdog(env, capsys, monkeypatch, quick_deadline):
    async def blocking_public_api(scope, receive, send):
        time.sleep(0.6)  # noqa: ASYNC251 - on purpose: holds the event loop like a sync boto3 call
        await asyncio.sleep(5)

    monkeypatch.setattr(bridge, "_public_api", blocking_public_api)
    capsys.readouterr()
    r = env["client"].get(f"/c/{INVITE}/api/notices")
    assert r.status_code == 504
    out = capsys.readouterr().out
    (slow,) = events(out, "http_slow")
    assert slow["blocked"] is True and "blocking_public_api" in slow["where"]


def test_a_request_is_finished_once_its_last_body_is_sent(env, capsys, monkeypatch, quick_deadline):
    """A sent response whose app coroutine returns late (a FileResponse in a sandbox frozen after the send, thawed
    minutes later) is no deadline cut: one http line with the send's status and ms, no slow line, no count."""

    async def sent_then_frozen(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        await asyncio.sleep(0.8)  # past SLOW_LOG_S, the watchdog and REQUEST_DEADLINE_S

    monkeypatch.setattr(bridge, "_public_api", sent_then_frozen)
    capsys.readouterr()
    r = env["client"].get(f"/c/{INVITE}/api/notices")
    assert r.status_code == 200 and r.text == "ok"
    time.sleep(0.1)
    out = capsys.readouterr().out
    (line,) = events(out, "http")
    assert line["s"] == 200 and "timeout" not in line and line["ms"] < 300
    assert not events(out, "http_slow") and "BridgeDeadline" not in metric_names(out)


def test_a_fast_request_logs_no_slow_line(env, capsys, monkeypatch, quick_deadline):
    monkeypatch.setattr(requestlog, "SLOW_LOG_S", 0.05)
    capsys.readouterr()
    assert env["client"].get(WELL_KNOWN).status_code == 200
    time.sleep(0.3)  # past the slow log and the watchdog: both were called off
    out = capsys.readouterr().out
    assert not events(out, "http_slow") and "timeout" not in events(out, "http")[0]
    assert "BridgeDeadline" not in metric_names(out)


def test_the_slow_line_is_logged_once_whichever_thread_comes_first():
    """The loop's callback and the watchdog thread may both fire: exactly one of them logs."""
    for _ in range(20):
        first = requestlog._once()
        start, wins = threading.Barrier(8), []

        def race(first=first, start=start, wins=wins):
            start.wait()
            if first():
                wins.append(1)

        threads = [threading.Thread(target=race) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(wins) == 1 and first() is False


def silent_agent(env, monkeypatch) -> list[dict]:
    """The PC gets the command and never answers; the commands it got are returned."""
    got = []
    monkeypatch.setattr(bridge, "_post_to_connection", lambda conn, message: got.append(message) or True)
    return got


def test_an_agent_wait_ends_before_the_request_deadline(env, capsys, monkeypatch, quick_deadline):
    """The wait for the PC stops AGENT_WAIT_MARGIN_S before the request is cut: the student hears the PC was slow,
    the slot is shut and the timeout counted, and the request is no deadline cut."""
    c = env["client"]
    token = connected_token(env)
    monkeypatch.setattr(bridge, "AGENT_WAIT_MARGIN_S", 0.15)
    monkeypatch.setattr(bridge, "AGENT_MIN_LEFT_S", 0.0)  # the 0.4 s request is short enough to send nothing
    got = silent_agent(env, monkeypatch)
    capsys.readouterr()
    r = mcp_call(c, token, "tools/call", {"name": "my_syllabus", "arguments": {"course": "x"}})
    result = r.json()["result"]
    assert result["isError"] and "제때 응답하지" in result["content"][0]["text"]
    out = capsys.readouterr().out
    assert "AgentOutcomeTimeout" in metric_names(out) and "BridgeDeadline" not in metric_names(out)
    (line,) = events(out, "http")
    assert "timeout" not in line and line["ms"] < 400
    slot = env["table"].get_item(Key={"PK": f"RESULT#{got[0]['request_id']}", "SK": "META"})["Item"]
    assert slot.get("taken") is True  # an answer arriving now is refused
    assert requestlog.time_left() is None  # outside a request: the full SNAPSHOT_WAIT_S


def test_an_agent_wait_cut_by_the_deadline_still_shuts_its_slot_and_counts(env, capsys, monkeypatch, quick_deadline):
    c = env["client"]
    token = connected_token(env)
    monkeypatch.setattr(bridge, "AGENT_WAIT_MARGIN_S", -5.0)  # waits past the deadline: cancelled in the wait
    monkeypatch.setattr(bridge, "AGENT_MIN_LEFT_S", 0.0)
    got = silent_agent(env, monkeypatch)
    capsys.readouterr()
    r = mcp_call(c, token, "tools/call", {"name": "my_syllabus", "arguments": {"course": "x"}})
    assert r.json()["error"]["code"] == -32001
    out = capsys.readouterr().out
    assert sorted(metric_names(out)) == ["AgentOutcomeTimeout", "BridgeDeadline"]
    slot = env["table"].get_item(Key={"PK": f"RESULT#{got[0]['request_id']}", "SK": "META"})["Item"]
    assert slot.get("taken") is True


def test_a_failed_cleanup_of_a_cut_agent_wait_is_logged_and_the_cut_goes_on(env, capsys, monkeypatch, quick_deadline):
    c = env["client"]
    token = connected_token(env)
    monkeypatch.setattr(bridge, "AGENT_WAIT_MARGIN_S", -5.0)
    monkeypatch.setattr(bridge, "AGENT_MIN_LEFT_S", 0.0)
    silent_agent(env, monkeypatch)
    take = store.take_result

    def take_or_fail(t, request_id, close=False):
        if close:
            raise RuntimeError("dynamodb down")
        return take(t, request_id)

    monkeypatch.setattr(store, "take_result", take_or_fail)
    capsys.readouterr()
    r = mcp_call(c, token, "tools/call", {"name": "my_syllabus", "arguments": {"course": "x"}})
    assert r.json()["error"]["code"] == -32001  # still the deadline's answer, not the cleanup's error
    out = capsys.readouterr().out
    (failed,) = events(out, "agent_cancel_cleanup_failed")
    assert failed["error"] == "RuntimeError" and "dynamodb down" not in out
    (line,) = events(out, "http")
    assert line["timeout"] is True


def test_nothing_goes_to_the_pc_with_too_little_of_the_request_left(env, capsys, monkeypatch, quick_deadline):
    """Under AGENT_MIN_LEFT_S left: the PC was slow, counted as a timeout; no rate count, in-flight slot,
    result slot or command."""
    c = env["client"]
    token = connected_token(env)
    got = silent_agent(env, monkeypatch)
    counted = []
    monkeypatch.setattr(store, "count_request", lambda *a, **k: counted.append(a) or True)
    capsys.readouterr()
    r = mcp_call(c, token, "tools/call", {"name": "my_syllabus", "arguments": {"course": "x"}})
    result = r.json()["result"]
    assert result["isError"] and "제때 응답하지" in result["content"][0]["text"]
    assert got == [] and counted == []
    rows = env["table"].scan()["Items"]
    assert not [row for row in rows if str(row["PK"]).startswith("RESULT#")]
    out = capsys.readouterr().out
    assert "AgentOutcomeTimeout" in metric_names(out) and "BridgeDeadline" not in metric_names(out)


def test_tool_lines_carry_counts_and_error_flags_never_the_words(env, capsys):
    c = env["client"]
    token = connected_token(env)
    capsys.readouterr()
    mcp_call(c, token, "tools/call", {"name": "search_notices", "arguments": {"query": "운해 장학 비밀단어"}})
    mcp_call(c, token, "tools/call", {"name": "search_notices", "arguments": {"query": "x", "category": "없는분류"}})
    mcp_call(c, token, "tools/call", {"name": "get_notice", "arguments": {"post_id": "dept-ee-1"}})
    out = capsys.readouterr().out
    found, unknown, got = events(out, "http")
    assert found["tool"] == "search_notices" and found["n"] == 0 and found["words"] == 3 and "err" not in found
    assert unknown["err"] == 1 and unknown["why"] == "unknown_category"
    assert got["n"] == 0
    assert "비밀단어" not in out and "운해" not in out
