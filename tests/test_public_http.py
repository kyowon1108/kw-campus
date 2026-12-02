import hashlib
import json

import boto3
import pytest
from starlette.testclient import TestClient

from kwcampus import public_data, public_http

TOKEN = "friend-token-0123456789abcdef"
H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def bridge_table():
    """kw-bridge, where Discord-issued invites live (a token not on the SSM list is looked up there)."""
    return boto3.resource("dynamodb").create_table(
        TableName="kw-bridge",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                              {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST")


@pytest.fixture
def client(aws, monkeypatch):
    aws["ssm"].put_parameter(Name="/kw/mcp/tokens", Type="String",
                             Value=json.dumps([hashlib.sha256(TOKEN.encode()).hexdigest()]))
    bridge_table()
    monkeypatch.setattr(public_http, "_tokens", None)
    public_data.clear_cache()
    table = aws["public"]
    for i, (cat, title, posted) in enumerate([
        ("academic", "2026학년도 동계 계절학기 수강신청 안내", "2026-11-04"),
        ("registration-scholarship", "국가장학금 2차 신청 안내", "2026-11-03"),
        ("general", "도서관 휴관 안내", "2026-10-30"),
    ]):
        table.put_item(Item={"PK": "SRC#kw-notice", "SK": f"N#{100 + i}", "post_id": str(100 + i), "title": title,
                             "category_id": cat, "department": "교육지원팀", "posted_date": posted,
                             "updated_date": posted, "pinned": False, "seed": True, "content_hash": "x",
                             "url": f"https://www.kw.ac.kr/ko/life/notice.jsp?BoardMode=view&DUID={100 + i}"})
    with TestClient(public_http.build_app()) as c:
        yield c


def rpc(client, method, params=None, rid=1):
    body = {"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params is not None else {})}
    r = client.post(f"/c/{TOKEN}/mcp", json=body, headers={**H, "MCP-Protocol-Version": "2025-06-18"})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_access_rules(client):
    assert client.get("/healthz").status_code == 200
    assert client.post("/c/not-a-real-token-123456789/mcp", json={}).status_code == 404
    assert client.get(f"/c/{TOKEN}/mcp").status_code == 405
    assert client.delete(f"/c/{TOKEN}/mcp").status_code == 405
    assert client.get("/mcp").status_code == 404


def test_mcp_tools_list_and_search(client):
    init = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}})
    assert "광운대학교" in init["instructions"]
    names = {t["name"] for t in rpc(client, "tools/list")["tools"]}
    assert names == {"list_notice_categories", "latest_notices", "search_notices", "get_notice",
                     "cafeteria_menu", "academic_calendar"}
    result = rpc(client, "tools/call", {"name": "search_notices", "arguments": {"query": "장학금", "category": "장학"}})
    rows = result["structuredContent"]["notices"]
    assert [r["title"] for r in rows] == ["국가장학금 2차 신청 안내"]
    assert "relaxed" not in result["structuredContent"]  # an exact hit says nothing more
    assert set(rows[0]) == {"post_id", "title", "category", "category_id", "department",
                            "posted_date", "updated_date", "pinned", "url"}  # no seed/hash/ttl


def test_json_api_for_local_kw_mcp(client):
    data = client.get(f"/c/{TOKEN}/api/notices?category=학사&limit=5").json()
    assert [n["post_id"] for n in data["notices"]] == ["100"]
    assert client.get(f"/c/{TOKEN}/api/menu?date=2026-11-05").json()["meals"] == []
    assert client.get(f"/c/{TOKEN}/api/calendar?from=2026-11-01&to=2026-11-30").json() == {"events": []}


def test_calendar_reads_only_the_years_around_today(client, monkeypatch):
    from datetime import UTC, datetime

    from kwcampus import campus

    years = []
    monkeypatch.setattr(campus, "calendar_events", lambda table, year: years.append(year) or [
        {"title": f"{year} 개강", "start": f"{year}-03-02", "end": f"{year}-03-02"}])
    this_year = datetime.now(UTC).astimezone(public_http.KST).year
    events = public_http.academic_calendar("0001-01-01", "9999-12-31")
    assert years == [this_year - 1, this_year, this_year + 1] and len(events) == 3
    years.clear()
    assert client.get(f"/c/{TOKEN}/api/calendar?from=0001-01-01&to=9999-12-31").status_code == 200
    assert len(years) == 3
    years.clear()
    assert public_http.academic_calendar("1990-01-01", "1990-12-31") == [] and years == []


def test_malformed_dates_and_limits_are_errors_not_silent_defaults(client):
    for bad in ("2026/11/01", "어제", "2026-13-40"):
        with pytest.raises(public_http.BadDate, match="YYYY-MM-DD"):
            public_http.search_notices("", None, bad)
        with pytest.raises(public_http.BadDate):
            public_http.academic_calendar(bad)
    with pytest.raises(public_http.BadDate):
        public_http.cafeteria_menu("다음 주 월요일")
    assert client.get(f"/c/{TOKEN}/api/notices?since=2026/11/01").json() == {"error": "bad_date", "expected": "YYYY-MM-DD"}
    assert client.get(f"/c/{TOKEN}/api/menu?date=nope").status_code == 400
    assert client.get(f"/c/{TOKEN}/api/calendar?from=x").status_code == 400
    for limit in ("%C2%B2", "9" * 40, "-1", ""):  # '²' passed isdigit() and crashed int()
        assert client.get(f"/c/{TOKEN}/api/notices?limit={limit}").status_code == 200
    result = rpc(client, "tools/call", {"name": "search_notices", "arguments": {"query": "", "since": "11/01"}})
    assert result["isError"] and "YYYY-MM-DD" in result["content"][0]["text"]


def test_json_api_filters_by_source_before_the_limit(client, aws):
    for i in range(30):
        aws["public"].put_item(Item={"PK": "SRC#dept-ee", "SK": f"N#{i}", "post_id": str(i), "source": "dept-ee",
                                     "title": f"학과 공지 {i}", "category_id": "dept-ee", "department": "",
                                     "posted_date": "2026-11-05", "updated_date": "2026-11-05", "pinned": False,
                                     "url": "u"})
    public_data.clear_cache()
    main = client.get(f"/c/{TOKEN}/api/notices?source=kw-notice&limit=3").json()["notices"]
    assert [n["post_id"] for n in main] == ["100", "101", "102"]
    assert client.get(f"/c/{TOKEN}/api/notices?source=nope").json()["error"] == "unknown_source"


def test_weekday_names_mean_the_next_such_day(monkeypatch):
    from datetime import date, datetime

    class Sunday(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 8, 10, 0, tzinfo=tz)

    monkeypatch.setattr(public_http, "datetime", Sunday)
    assert public_http._resolve_day("월") == date(2026, 11, 9)
    assert public_http._resolve_day("일요일") == date(2026, 11, 8)
    assert public_http._resolve_day("내일") == date(2026, 11, 9)


def test_tool_failures_are_not_logged_at_info():
    import logging

    assert logging.getLogger("mcp").level == logging.WARNING
    assert not logging.getLogger("mcp.server.mcpserver.server").isEnabledFor(logging.INFO)


def test_tokens_load_in_a_fresh_container_where_monotonic_is_near_zero(aws, monkeypatch):
    import time

    aws["ssm"].put_parameter(Name="/kw/mcp/tokens", Type="String",
                             Value=json.dumps([hashlib.sha256(TOKEN.encode()).hexdigest()]))
    monkeypatch.setattr(public_http, "_tokens", None)
    monkeypatch.setattr(time, "monotonic", lambda: 1.0)
    assert public_http._token_ok(TOKEN)


def test_a_local_token_needs_no_lookup(monkeypatch):
    monkeypatch.setattr(public_http, "_tokens", frozenset({hashlib.sha256(TOKEN.encode()).hexdigest()}))
    assert public_http._token_ok(TOKEN)  # no AWS here at all


def test_unknown_category_is_an_error_with_the_valid_labels(client):
    r = client.get(f"/c/{TOKEN}/api/notices?category=급식")
    assert r.status_code == 400 and r.json()["error"] == "unknown_category" and "학사" in r.json()["valid"]
    assert [n["post_id"] for n in client.get(f"/c/{TOKEN}/api/notices?category=장학금").json()["notices"]] == ["101"]
    result = rpc(client, "tools/call", {"name": "latest_notices", "arguments": {"category": "급식"}})
    assert result["isError"] is True and "unknown_category" in result["content"][0]["text"]


def call(client, name, **arguments):
    return rpc(client, "tools/call", {"name": name, "arguments": arguments})


def test_a_relaxed_search_says_how_it_read_the_words(client):
    out = call(client, "search_notices", query="계절 신청 언제까지")["structuredContent"]
    assert [n["post_id"] for n in out["notices"]] == ["100"]
    assert out["relaxed"] is True and out["query_used"] == ["계절(계절학기/계절수업)"]
    assert out["dropped"] == ["신청", "언제까지"] and "query_used" in out["note"]
    assert "tried" not in out and "next" not in out


def test_a_true_zero_says_what_was_tried_and_where_to_go(client):
    out = call(client, "search_notices", query="드랍 언제까지")["structuredContent"]
    assert out["notices"] == [] and out["tried"] == ["드랍(수강포기/수강철회)"] and out["dropped"] == ["언제까지"]
    assert 'academic_calendar(query="수강포기")' in out["next"] and "다시 찾지 말고" in out["next"]
    assert "school_guide" not in out["next"]  # the public server has no school_guide
    dated = call(client, "search_notices", query="국장", category="장학", year=2019)["structuredContent"]
    assert dated["notices"] == [] and "year" in dated["next"] and "category를 빼면" in dated["next"]
    last_year = call(client, "search_notices", query="운해 장학 작년")["structuredContent"]
    assert last_year["year_hint"].startswith("작년 공지만 보려면 year=")


def test_year_and_until_on_the_tool_and_the_api(client):
    assert [n["post_id"] for n in call(client, "search_notices", query="안내", until="2026-11-03")[
        "structuredContent"]["notices"]] == ["101", "102"]
    assert call(client, "search_notices", query="안내", year=2025)["structuredContent"]["notices"] == []
    assert call(client, "search_notices", query="안내", year=25)["isError"]
    api = client.get(f"/c/{TOKEN}/api/notices?q=안내&until=2026-11-03").json()
    assert [n["post_id"] for n in api["notices"]] == ["101", "102"]
    assert [n["post_id"] for n in client.get(f"/c/{TOKEN}/api/notices?year=2026").json()["notices"]] == [
        "100", "101", "102"]
    for bad in ("26", "0000", "0999", "２０２５"):
        r = client.get(f"/c/{TOKEN}/api/notices?year={bad}")
        assert r.status_code == 400 and r.json() == {"error": "bad_year", "expected": "YYYY"}
    assert client.get(f"/c/{TOKEN}/api/notices?until=어제").json()["error"] == "bad_date"


def test_the_api_carries_the_search_hints(client):
    exact = client.get(f"/c/{TOKEN}/api/notices?q=국장 언제").json()  # the released PC agent: exact only
    assert exact["notices"] == [] and "relaxed" not in exact and exact["tried"] == ["국장 언제"]
    relaxed = client.get(f"/c/{TOKEN}/api/notices?q=국장 언제&relax=1").json()
    assert [n["post_id"] for n in relaxed["notices"]] == ["101"] and relaxed["relaxed"] is True
    assert relaxed["notices"][0]["match"] == "relaxed"
    assert relaxed["query_used"] == ["국장(국가장학/국가장학금)"] and relaxed["max_limit"] == 50
    zero = client.get(f"/c/{TOKEN}/api/notices?q=졸작&relax=true").json()
    assert zero["notices"] == [] and zero["tried"] == ["졸작(졸업작품)"] and "school_guide" in zero["next"]
    plain = client.get(f"/c/{TOKEN}/api/notices?category=학사").json()
    assert set(plain) == {"notices", "max_limit", "source", "unofficial"}  # a list without q: as before


def test_a_department_without_a_board_is_not_collected(client):
    r = client.get(f"/c/{TOKEN}/api/notices?category=수학과&q=장학")
    assert r.status_code == 400 and r.json()["reason"] == "not_collected" and r.json()["error"] == "unknown_category"
    result = call(client, "search_notices", query="장학", category="환경공학과")
    assert result["isError"] and "수집하지 않아요" in result["content"][0]["text"]
    assert "학사" not in result["content"][0]["text"]  # not the long list of labels


def test_internal_calls_get_rows_and_leave_the_log_line_alone(client):
    from kwcampus import obs

    notes, reset = obs.start_notes()
    try:
        rows = public_http.search_notices("", "학사", None, 20)
        assert isinstance(rows, list) and [r["post_id"] for r in rows] == ["100"]
        assert public_http.find_notices("국장 언제") == public_http.search_notices("국장 언제") == []  # exact only
        assert public_http.find_notices("국가장학금")[0]["post_id"] == "101"
        assert notes == {}  # only the tool itself counts what it found (n=, words=)
    finally:
        obs._NOTES.reset(reset)
