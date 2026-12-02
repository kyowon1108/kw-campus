"""Public MCP server + small JSON API, served by uvicorn behind the Lambda Web Adapter.

Routes (everything else is 404):
  GET  /healthz                      readiness check for the adapter
  POST /c/<token>/mcp                MCP Streamable HTTP, stateless, JSON responses
  GET  /c/<token>/api/notices        JSON for the local kw-mcp (latest or ?q= search; ?source= boards;
                                     ?open_only=true or ?deadline_after=YYYY-MM-DD: deadline not passed)
  GET  /c/<token>/api/menu           cafeteria menu (?date=YYYY-MM-DD, default today KST)
  GET  /c/<token>/api/calendar       academic calendar (?from=&to=, default next 30 days)

<token> is a per-person invite token (invites.py): on the hand-made SSM list /kw/mcp/tokens (SHA-256
hashes only) or issued in Discord (kw-bridge INVITE#<hash>, not revoked).
GET/DELETE on the MCP path return 405 so no long-lived SSE stream can hold a Lambda.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import boto3
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from kwcampus import campus, invites, public_data
from kwcampus.config import KST, PUBLIC_TABLE
from kwcampus.obs import note

_PATH = re.compile(r"^/c/([A-Za-z0-9_-]{20,80})(/mcp|/api/notices|/api/menu|/api/calendar)/?$")

INSTRUCTIONS = """\
광운대학교 공개 공지(www.kw.ac.kr 메인 공지·취업게시판·종합 FAQ, 학과 게시판)를 조회합니다. 비공식 도구이며 제목·날짜·분류·부서·링크가 기본입니다.
- 분류는 일반, 학사, 학생, 봉사, 등록/장학, 입학, 시설, 병무, 외부, 국제교류, 국제학생(메인 공지), 취업(취업게시판), FAQ, 학과 이름(인공지능융합대학, 전자정보공과대학, 전자공학과 등), 부서·사업단 게시판 이름(경력개발팀, 국제처 유학생, 일반대학원, 반도체특성화대학사업단 등)입니다. "장학금", "채용", "국제", "학과"(모든 학과), 이름 일부("건축")도 받습니다. 정보융합학부처럼 게시판이 따로 없는 학부 이름을 주면 단과대 게시판에서 그 학부 글과 단과대 전체 글만 돌려줍니다. 없는 분류는 unknown_category 오류와 쓸 수 있는 분류 목록을 돌려줍니다.
- 분류 없이 받은 최신 목록에는 FAQ가 빠집니다. 여러 게시판이 같은 제목으로 올린 공지는 하나로 묶고 나머지 post_id를 also에, 그 게시판을 also_boards에 넣습니다.
- 학사·장학·취업·국제·학과 공지 일부에는 extracted(마감·대상·자격·신청 방법·금액·문의 부서)와 deadline(아직 남은 가장 이른 신청마감, 없으면 가장 이른 마감)이 붙습니다. AI가 본문에서 뽑은 것이라 틀릴 수 있으니 중요한 날짜는 url 원문으로 확인하라고 안내하세요. 없는 공지는 원문 링크를 안내하세요.
- open_only=True면 마감이 오늘 이후인 공지만, deadline_after(YYYY-MM-DD)면 그날 이후 마감인 공지만 돌려줍니다(예: 아직 신청할 수 있는 장학금). 날짜는 한국 시간 기준입니다.
- 학식(함지마루 주간 식단)과 학사일정(학교 학사일정 페이지)도 조회할 수 있습니다.
"""
READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)

mcp = MCPServer("kw-campus-public", instructions=INSTRUCTIONS, log_level="WARNING",
                subscriptions=False)  # no never-ending subscriptions/listen stream on Lambda (see bridge/app.py)
# The SDK logs every failed tool call at INFO with its arguments' error text. Set explicitly: only
# the first MCPServer's log_level reaches basicConfig, and this module is imported first.
logging.getLogger("mcp").setLevel(logging.WARNING)

# Years of calendar the store keeps around today; asking for more never reads more.
CALENDAR_YEARS_AROUND = 1


def _table():
    return boto3.resource("dynamodb").Table(PUBLIC_TABLE)


class BadDate(ToolError):
    """A date that was given but isn't YYYY-MM-DD (never silently treated as "no date")."""


def _date(value: str | None, name: str = "date") -> date | None:
    v = (value or "").strip()
    if not v:
        return None
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v):
            return date.fromisoformat(v)
    except ValueError:
        pass
    raise BadDate(f"{name}는 YYYY-MM-DD 형식이어야 합니다(예: 2026-11-01).")


@mcp.tool(annotations=READ_ONLY)
def list_notice_categories() -> list[dict[str, Any]]:
    """공지 분류 목록과 분류별로 저장된 공지 수."""
    return public_data.categories(_table())


@mcp.tool(annotations=READ_ONLY)
def latest_notices(category: str | None = None, limit: int = 10, include_pinned: bool = True,
                   open_only: bool = False, deadline_after: str | None = None) -> list[dict[str, Any]]:
    """최신 공지(게시일 역순). category로 분류를 거르고(예: "학사", "장학"), include_pinned=False면 상단 고정 글을 뺍니다.
    open_only=True면 마감(deadline)이 오늘 이후인 공지만, deadline_after(YYYY-MM-DD)면 그날 이후 마감인 공지만 돌려줍니다."""
    try:
        return public_data.latest(_table(), category, limit, include_pinned, open_only=open_only,
                                  deadline_after=_date(deadline_after, "deadline_after"))
    except public_data.UnknownCategory as e:  # the model should see which labels exist
        raise ToolError(str(e)) from None


@mcp.tool(annotations=READ_ONLY)
def search_notices(query: str, category: str | None = None, since: str | None = None, limit: int = 20,
                   open_only: bool = False, deadline_after: str | None = None) -> list[dict[str, Any]]:
    """제목·부서와 공지 본문에서 읽어 둔 대상·자격·신청 방법·금액·마감·요약(extracted)에서 검색합니다. 띄어쓴 단어가 모두
    들어간 공지만 찾고, 제목·부서에 모두 들어간 공지를 먼저 돌려줍니다. 결과가 비면 다른 말로 다시 찾으세요(예: 세부전공 →
    전공 변경·전공배정, 드랍 → 수강포기). since는 YYYY-MM-DD(그날 이후 게시).
    open_only=True면 마감이 오늘 이후인 공지만, deadline_after(YYYY-MM-DD)면 그날 이후 마감인 공지만 찾습니다.
    2022년 3월 이후의 지난 공지도 찾습니다. archived: true인 결과는 지난 목록에서 찾은 글이라 제목·게시일·링크만 있으니,
    게시일을 밝히고 올해 일정은 새 공지로 확인하라고 알리세요."""
    try:
        rows = public_data.search(_table(), query, category, _date(since, "since"), limit, open_only=open_only,
                                  deadline_after=_date(deadline_after, "deadline_after"))
    except public_data.UnknownCategory as e:
        note(why="unknown_category")
        raise ToolError(str(e)) from None
    note(n=len(rows), old=sum(1 for r in rows if r.get("archived")), words=len(query.split()))
    return rows


@mcp.tool(annotations=READ_ONLY)
def get_notice(post_id: str) -> dict[str, Any]:
    """post_id로 공지 하나를 봅니다(제목·분류·부서·날짜·링크, 있으면 deadline과 extracted).
    read가 있으면 공지를 다 읽지 못한 것입니다(missing: body·images·files). 그때는 학생에게 원문의 포스터나 글을
    직접 확인하라고 알려 주세요."""
    row = public_data.get(_table(), post_id)
    note(n=int(row is not None))
    return row or {"error": "not_found", "post_id": post_id}


_WEEKDAYS = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}


def _resolve_day(value: str | None) -> date:
    today = datetime.now(UTC).astimezone(KST).date()
    v = (value or "").strip()
    if not v or v in ("오늘", "today"):
        return today
    if v in ("내일", "tomorrow"):
        return today + timedelta(days=1)
    if m := re.fullmatch(r"([월화수목금토일])(?:요일)?", v):  # the next such day, today included
        return today + timedelta(days=(_WEEKDAYS[m.group(1)] - today.weekday()) % 7)
    return _date(v, "day")  # not empty here, so a date or BadDate


def _events_between(start: date, end: date, query: str | None = None) -> list[dict[str, Any]]:
    """Events overlapping start..end. One stored item per year, and only years around today are
    read, so a span like 0001-01-01..9999-12-31 costs three reads, not ten thousand."""
    table = _table()
    this_year = datetime.now(UTC).astimezone(KST).year
    events = []
    for year in range(max(start.year, this_year - CALENDAR_YEARS_AROUND),
                      min(end.year, this_year + CALENDAR_YEARS_AROUND) + 1):
        events.extend(campus.calendar_events(table, year))
    terms = [t.casefold() for t in (query or "").split()]
    return [e for e in events
            if e["end"] >= start.isoformat() and e["start"] <= end.isoformat()
            and all(t in e["title"].casefold() for t in terms)]


@mcp.tool(annotations=READ_ONLY)
def cafeteria_menu(day: str | None = None) -> dict[str, Any]:
    """함지마루 학식 메뉴. day는 "오늘"(기본), "내일", "월"~"금"(오늘부터 가장 가까운 그 요일), 또는 YYYY-MM-DD.
    이번 주(또는 저장된 주) 메뉴만 있습니다."""
    target = _resolve_day(day)
    found = campus.menu_for(_table(), target)
    return found or {"date": target.isoformat(), "meals": [], "note": "이 날짜의 식단이 없습니다(주말·공휴일이거나 아직 수집 전)."}


@mcp.tool(annotations=READ_ONLY)
def academic_calendar(start: str | None = None, end: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
    """학사일정. start~end(YYYY-MM-DD, 기본: 오늘부터 30일) 사이에 걸친 일정을 돌려줍니다. query로 제목을 거릅니다(예: "수강신청", "기말")."""
    s = _date(start, "start") or datetime.now(UTC).astimezone(KST).date()
    e = _date(end, "end") or s + timedelta(days=30)
    return _events_between(s, e, query)


# Hashes taken without a lookup: KW_LOCAL_TOKEN's, for local runs only (see the bottom of this file).
_tokens: frozenset[str] | None = None


def _token_ok(token: str) -> bool:
    """A live invite token. invites keeps each answer a minute, hits and misses alike, so a busy
    extension costs one SSM read and at most one DynamoDB read a minute, and a withdrawn invite stops
    working here within that minute."""
    if _tokens and hashlib.sha256(token.encode()).hexdigest() in _tokens:
        return True
    return invites.check(token) is not None


_BAD_DATE = {"error": "bad_date", "expected": "YYYY-MM-DD"}


def _campus_api(kind: str, request: Request) -> JSONResponse:
    q = request.query_params
    try:
        if kind == "/api/menu":
            return JSONResponse(cafeteria_menu(q.get("date")))
        return JSONResponse({"events": academic_calendar(q.get("from"), q.get("to"), q.get("q"))})
    except BadDate:
        return JSONResponse(_BAD_DATE, status_code=400)


def _notices_api(request: Request) -> JSONResponse:
    q = request.query_params
    table = _table()
    raw_limit = q.get("limit", "")
    # ASCII digits only: str.isdigit() also passes "²", which int() rejects (a 500 before).
    limit = int(raw_limit) if re.fullmatch(r"[0-9]{1,3}", raw_limit) else 20
    # ?source=kw-notice (repeatable) keeps only those boards, before the limit (campus alerts want the main board)
    sources = tuple(q.getlist("source")) or None
    if sources and not set(sources) <= set(public_data.SOURCES):
        return JSONResponse({"error": "unknown_source", "valid": list(public_data.SOURCES)}, status_code=400)
    try:
        # kw-mcp's my_notices asks for every department board and keeps the student's own on the PC,
        # so those boards get the larger cap (the department never comes here).
        cap = public_data.DEPARTMENT_LIMIT if public_data.only_departments(q.get("category")) else public_data.MAX_LIMIT
        deadline = {"open_only": q.get("open_only", "false") == "true",
                    "deadline_after": _date(q.get("deadline_after"), "deadline_after")}
        if q.get("q"):
            rows = public_data.search(table, q["q"], q.get("category"), _date(q.get("since"), "since"), limit,
                                      sources=sources, max_limit=cap, **deadline)
        else:  # `since` must hold here too: kw-mcp's "new notices" ask without a query
            rows = public_data.latest(table, q.get("category"), limit, q.get("pinned", "true") != "false",
                                      _date(q.get("since"), "since"), sources=sources, max_limit=cap, **deadline)
    except public_data.UnknownCategory as e:
        return JSONResponse(e.as_dict(), status_code=400)
    except BadDate:
        return JSONResponse(_BAD_DATE, status_code=400)
    # max_limit: the cap this answer was cut at, so kw-mcp says "older posts may be missing" only when
    # the rows actually reached it (it can't tell 50 posts from a cut at 50 otherwise).
    return JSONResponse({"notices": rows, "max_limit": cap, "source": "광운대 공개 공지(메인·학과·취업 게시판)",
                         "unofficial": True})


def build_app():
    """A fresh ASGI app. The MCP session manager can start only once per instance, so tests
    build one per client; uvicorn imports the module-level ``app`` once per container."""
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        # Behind API Gateway the Host header is the execute-api domain; access is gated by the path token.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await inner(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        path, method = scope["path"], scope["method"]
        if path == "/healthz":
            await PlainTextResponse("ok")(scope, receive, send)
            return
        match = _PATH.match(path)
        if not match or not _token_ok(match.group(1)):
            await PlainTextResponse("not found", status_code=404)(scope, receive, send)
            return
        if match.group(2) == "/mcp":
            if method != "POST":
                await PlainTextResponse("method not allowed", status_code=405, headers={"Allow": "POST"})(scope, receive, send)
                return
            await inner({**scope, "path": "/mcp", "raw_path": b"/mcp"}, receive, send)
            return
        if method != "GET":
            await PlainTextResponse("method not allowed", status_code=405, headers={"Allow": "GET"})(scope, receive, send)
            return
        request = Request(scope, receive)
        response = _notices_api(request) if match.group(2) == "/api/notices" else _campus_api(match.group(2), request)
        await response(scope, receive, send)

    return app


app = build_app()


if os.environ.get("KW_LOCAL_TOKEN"):  # local runs only: accept one token without SSM or DynamoDB
    _tokens = frozenset({hashlib.sha256(os.environ["KW_LOCAL_TOKEN"].encode()).hexdigest()})
