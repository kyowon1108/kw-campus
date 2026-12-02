"""The connector's read_notice (bridge/notice_reader.py over kw_mcp.notices).

Synthetic pages shaped like the real boards; made-up titles and text, and the only "names" are
made up to check that they are masked. The school sites are an httpx MockTransport (no network);
DynamoDB is moto."""

import asyncio
import base64
import json
import struct
import zlib
from datetime import UTC, datetime

import httpx
import pytest
import test_bridge
from kw_mcp import notices
from mcp.server.mcpserver.exceptions import ToolError
from test_bridge import FakeDevice, mcp_call, oauth, register, tool

from kwcampus import (
    aicon,
    deptboards,
    politeness,
    public_data,
    smallboards,
    wixfeeds,
    wwwboards,
)
from kwcampus.bridge import app as bridge
from kwcampus.bridge import notice_reader, store
from kwcampus.config import KST
from kwcampus.kwnotice.source import build_detail_url
from kwcampus.kwnotice.values import DUID

env = test_bridge.env  # the bridge app, its kw-bridge table and kw-public, under moto

PAGE_URL = "https://electric.kw.ac.kr/community/s_notice.php?BoardMode=view&UID=950"
POSTER = "https://www.kw.ac.kr/KWData/webeditor/2026/poster.png"
PAGE = """<html><head><meta charset="UTF-8"><title>광운대학교 전기공학과</title></head><body>
<div id="contentArea" class="list_view">
<div class="view_top"><h3>2026 테스트 취업 특강 안내</h3><ul><li><span>관리자</span></li><li><span>2026-11-04</span></li>
<li class="hit"><span>10</span></li></ul></div>
<div class="view_file"><span><a href='/LIB/PHP_FUNC/Download.php?param=f1'><img src='/Board/img/icon_download.png'> 신청서.txt</a></span></div>
<div class="view_con"><p>특강을 엽니다. 문의는 홍길동 조교(010-1234-5678)에게 하세요.</p>
<p><img src="https://www.kw.ac.kr/KWData/webeditor/2026/poster.png" alt="특강 포스터"></p></div>
</div></body></html>"""
WIX_URL = "https://www.kwmedia.info/post/test-notice"
WIX_PAGE = """<html><head><meta property="article:published_time" content="2026-11-01T01:00:00Z"></head><body>
<article><h1 data-hook="post-title">테스트 공지</h1><div data-hook="post-description"><p>본문입니다.</p>
<img src="https://static.wixstatic.com/media/abc~mv2.jpg/v1/fill/w_800,h_600/abc~mv2.jpg"></div></article></body></html>"""


def png(width: int, height: int, pad: int = 0) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    extra = chunk(b"tEXt", b"pad\x00" + b"x" * pad) if pad else b""
    rows = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)) + extra
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class School:
    """The school sites: url -> response; every request is recorded."""

    def __init__(self, pages: dict[str, httpx.Response]):
        self.pages, self.requests = pages, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.pages.get(str(request.url)) or httpx.Response(404)


def html(text: str) -> httpx.Response:
    return httpx.Response(200, content=text.encode(), headers={"Content-Type": "text/html; charset=UTF-8"})


@pytest.fixture
def school(env, monkeypatch):
    notices.clear_cache()
    site = School({PAGE_URL: html(PAGE), POSTER: httpx.Response(200, content=png(600, 800)),
                   "https://electric.kw.ac.kr/LIB/PHP_FUNC/Download.php?param=f1": httpx.Response(
                       200, content="신청자: 김철수 학생\n제출 기한: 11월 10일".encode())})
    monkeypatch.setattr(notice_reader, "_transport", httpx.MockTransport(site))
    monkeypatch.setattr(notice_reader, "MIN_INTERVAL_S", 0.0)  # the interval has its own test
    yield site
    notices.clear_cache()


def _connected(env):
    c, device = env["client"], FakeDevice()
    register(c, device)
    store.add_connection(env["table"], device.uid, "conn-1", 3)
    _, tokens = oauth(c, device)
    return c, tokens["access_token"]


def _day() -> str:
    return datetime.now(UTC).astimezone(KST).strftime("%Y-%m-%d")


def _count(env, host: str) -> dict:
    return env["table"].get_item(Key={"PK": f"NOTICEHOST#{host}", "SK": f"DAY#{_day()}"}).get("Item") or {}


GNU_ROW = """<div class="clearfix pr bl"><div class="e_num">71</div><div class="e_subject">
<a href="https://www.kwuaa.com/bbs/board.php?bo_table=notice&amp;wr_id=86">장학생 선발 안내</a></div>
<div class="m_view"><div class="e_date">08-28</div></div></div>"""


# --- one list of hosts ----------------------------------------------------------------------------

# Boards kw-campus collects ahead of the released extension (kw-mcp 1.1.0, whose tables the bridge also
# runs): their notices are listed and searched, but read_notice can't open those on new hosts, and their
# post ids don't map to a URL, until kw-mcp's DEPT_BOARDS lists them. Add them there in the next kw-mcp
# release, then empty this set.
AHEAD_OF_KW_MCP: frozenset[str] = frozenset()


def test_allowed_hosts_are_the_collectors_hosts():
    known = [b for b in deptboards.BOARDS if b.key not in AHEAD_OF_KW_MCP]
    assert AHEAD_OF_KW_MCP <= {b.key for b in deptboards.BOARDS} and not AHEAD_OF_KW_MCP & set(notices.DEPT_BOARDS)
    assert notices.DEPT_BOARDS == {b.key: (b.name, b.host, b.path, b.group) for b in known}
    assert notices.WIX_SITES == {f.key: (f.name, f.host) for f in wixfeeds.FEEDS}
    assert {notices.WWW_BOARDS[b.source] for b in wwwboards.BOARDS} == {b.path for b in wwwboards.BOARDS}
    gnu = [b for b in smallboards.BOARDS if b.kind == "gnuboard"]  # 총동문회; 총학생회 and 현장실습 are never read
    assert notices.GNU_BOARDS == {b.key: (b.name, b.host, b.path.split("bo_table=")[1]) for b in gnu}
    assert notices.PAGE_HOSTS == {"www.kw.ac.kr", aicon.HOST, *(b.host for b in known),
                                  *(f.host for f in wixfeeds.FEEDS), *(b.host for b in gnu)}
    assert notices.DEPARTMENT_OF_HOST[aicon.HOST] == aicon.CATEGORY_NAME
    assert all(host in politeness.ROBOTS for host in notices.PAGE_HOSTS)  # every page host was checked by hand
    assert "job.kw.ac.kr" in politeness.ROBOTS and "job.kw.ac.kr" in notices.PAGE_HOSTS  # 경력개발팀 (Crawl-delay 10)


def test_every_collected_notice_link_is_readable():
    """school_notices / latest_notices / search_notices / get_notice rows carry `url`; the reader takes it
    (but for the boards on hosts the released kw-mcp doesn't know yet)."""
    ahead = [b for b in deptboards.BOARDS if b.host not in notices.PAGE_HOSTS]
    assert {b.key for b in ahead} <= AHEAD_OF_KW_MCP
    for b in ahead:
        with pytest.raises(notices.NoticeError):
            notices.check_url(b.post_url("123"))
    links = [b.post_url("123") for b in deptboards.BOARDS if b not in ahead] + [b.post_url("456") for b in wwwboards.BOARDS]
    links += [str(build_detail_url(DUID("53151"))), f"https://{aicon.HOST}/administration/notice.php?admin_mode=read&no=3525"]
    links += [f"https://{f.host}/post/some-post" for f in wixfeeds.FEEDS]
    links += [smallboards.parse_gnuboard(GNU_ROW, smallboards.ALUMNI, datetime(2026, 11, 7).date())[0].source_url]
    for link in links:
        assert notices.check_url(link) == link
    assert notices.url_for_post_id("alumni-86") == "https://www.kwuaa.com/bbs/board.php?bo_table=notice&wr_id=86"
    for link in ("https://www.kwu-studentcouncil.co.kr/notices/cl1789744612718sbnrjp7",
                 "https://internship.kw.ac.kr/home/notice/view.do?bbsSeq=689", "https://internship.kw.ac.kr/index.do"):
        with pytest.raises(notices.NoticeError):  # 총학생회 and 현장실습 notices are links only
            notices.check_url(link)
    for source, raw in [("kw-notice", "53151"), ("dept-ee", "646"), ("dept-chemng", "78"), ("aicon", "3525"), ("kw-job", "9")]:
        url = (str(build_detail_url(DUID(raw))) if source == "kw-notice" else
               f"https://{aicon.HOST}/administration/notice.php?admin_mode=read&no={raw}" if source == "aicon" else
               next(b for b in wwwboards.BOARDS if b.source == source).post_url(raw) if source.startswith("kw-") else
               next(b for b in deptboards.BOARDS if b.source == source).post_url(raw))
        row = public_data.public_view({"SK": f"N#{raw}", "post_id": raw, "source": source, "url": url})
        assert row["url"] == url and notices.url_for_post_id(row["post_id"]) == url


# --- through the connector ------------------------------------------------------------------------

def test_read_notice_through_the_connector(env, school):
    c, token = _connected(env)
    listed = {t["name"]: t for t in mcp_call(c, token, "tools/list").json()["result"]["tools"]}
    assert "read_notice" in listed and "outputSchema" not in listed["read_notice"]
    assert "KLAS_CONTENT" in listed["read_notice"]["description"]
    result = tool(c, token, "read_notice", url=PAGE_URL, images=True)
    assert not result.get("isError"), result
    blocks = result["content"]
    assert [b["type"] for b in blocks] == ["text", "text", "image"]
    data = json.loads(blocks[0]["text"])
    assert (data["title"], data["date"], data["department"]) == ("2026 테스트 취업 특강 안내", "2026-11-04", "전기공학과")
    assert "홍길동" not in data["body"] and "[REDACTED_NAME]" in data["body"]
    assert "010-1234-5678" not in data["body"] and data["body"].startswith("<<<KLAS_CONTENT")
    assert base64.b64decode(blocks[2]["data"]) == png(600, 800) and blocks[2]["mimeType"] == "image/png"
    assert [str(r.url) for r in school.requests] == [PAGE_URL, POSTER]
    assert all(r.headers["user-agent"].startswith("kw-mcp/") for r in school.requests)
    page_count, image_count = _count(env, "electric.kw.ac.kr"), _count(env, "www.kw.ac.kr")
    assert page_count["n"] == 1 and image_count["n"] == 1
    assert int(page_count["ttl"]) > datetime.now(UTC).timestamp() + 86400


def test_attachment_text_is_masked_too(env, school):
    blocks = asyncio.run(notice_reader.read_notice(url=PAGE_URL, attachment=1))
    data = json.loads(blocks[0].text)
    assert data["file"] == "신청서.txt" and "김철수" not in data["text"] and "제출 기한" in data["text"]


def test_post_id_uses_the_stored_link(env, school):
    hex_id = "0123456789abcdef01234567"
    env["public"].put_item(Item={
        "PK": "SRC#dept-media", "SK": f"N#{hex_id}", "source": "dept-media", "post_id": hex_id, "title": "테스트 공지",
        "category_id": "dept-media", "department": "미디어커뮤니케이션학부", "posted_date": "2026-11-01",
        "updated_date": "2026-11-01", "url": WIX_URL, "pinned": False, "ttl": int(datetime.now(UTC).timestamp()) + 86400})
    public_data.clear_cache()
    school.pages[WIX_URL] = html(WIX_PAGE)
    blocks = asyncio.run(notice_reader.read_notice(post_id=f"dept-media-{hex_id}"))
    data = json.loads(blocks[0].text)
    assert (data["title"], data["source_url"]) == ("테스트 공지", WIX_URL)
    # Wix's file host has no robots record: listed, never requested from the connector
    shown = asyncio.run(notice_reader.read_notice(url=WIX_URL, images=True))
    image = json.loads(shown[0].text)["images"][0]
    assert "robots" in image["skipped"] and len(shown) == 1
    assert not any(r.url.host == "static.wixstatic.com" for r in school.requests)


def test_post_id_of_an_expired_notice_is_built_from_the_id(env, school):
    public_data.clear_cache()
    blocks = asyncio.run(notice_reader.read_notice(post_id="dept-electric-950"))
    assert json.loads(blocks[0].text)["source_url"] == PAGE_URL


def test_off_list_url_is_refused_without_a_request(env, school):
    with pytest.raises(ToolError, match="광운대 공지 사이트"):
        asyncio.run(notice_reader.read_notice(url="https://www.other-university.ac.kr/notice/1"))
    with pytest.raises(ToolError, match="robots"):
        asyncio.run(notice_reader.read_notice(url=WIX_URL + "?lightbox=1"))  # its robots.txt disallows this
    assert school.requests == []


# --- politeness -------------------------------------------------------------------------------------

def test_daily_cap_per_host(env, school):
    env["table"].put_item(Item={"PK": "NOTICEHOST#electric.kw.ac.kr", "SK": f"DAY#{_day()}",
                                "n": notice_reader.DAILY_CAP, "next_at": 0, "ttl": 2**31 - 1})
    with pytest.raises(ToolError, match=f"오늘 이 연결 서버가 electric.kw.ac.kr에서 읽을 수 있는 횟수\\({notice_reader.DAILY_CAP}번\\)"):
        asyncio.run(notice_reader.read_notice(url=PAGE_URL))
    assert school.requests == []
    assert _count(env, "electric.kw.ac.kr")["n"] == notice_reader.DAILY_CAP  # a refusal doesn't count


def test_daily_cap_on_an_image_host_skips_the_image(env, school):
    env["table"].put_item(Item={"PK": "NOTICEHOST#www.kw.ac.kr", "SK": f"DAY#{_day()}",
                                "n": notice_reader.DAILY_CAP, "next_at": 0, "ttl": 2**31 - 1})
    blocks = asyncio.run(notice_reader.read_notice(url=PAGE_URL, images=True))
    assert len(blocks) == 1 and "횟수" in json.loads(blocks[0].text)["images"][0]["skipped"]


def test_interval_is_shared_by_every_instance(env):
    now, waits = [1_800_000_000.0], []

    async def sleep(seconds):
        waits.append(round(seconds, 2))
        now[0] += seconds

    first = notice_reader.BridgeGate(env["table"], clock=lambda: now[0], sleep=sleep)
    second = notice_reader.BridgeGate(env["table"], clock=lambda: now[0], sleep=sleep)  # another Lambda instance
    asyncio.run(first.before(PAGE_URL))
    asyncio.run(second.before(PAGE_URL))
    asyncio.run(first.before("https://ee.kw.ac.kr/x"))  # another host: no wait
    assert waits == [notice_reader.MIN_INTERVAL_S]
    day = datetime.fromtimestamp(now[0], UTC).astimezone(KST).strftime("%Y-%m-%d")
    item = env["table"].get_item(Key={"PK": "NOTICEHOST#electric.kw.ac.kr", "SK": f"DAY#{day}"})["Item"]
    assert item["n"] == 2


def test_a_hosts_crawl_delay_spaces_the_connectors_requests(env):
    """job.kw.ac.kr's robots.txt asks for Crawl-delay: 10. The connector waits that long between two requests
    there (from any instance), and keeps its own interval elsewhere."""
    now, waits = [1_800_000_000.0], []

    async def sleep(seconds):
        waits.append(round(seconds, 2))
        now[0] += seconds

    job = "https://job.kw.ac.kr/community/notice.php?BoardMode=view&UID=12631"
    assert notice_reader.gap_s(job) == politeness.crawl_delay(job) == 10 and notice_reader.gap_s(PAGE_URL) == 3.0
    first = notice_reader.BridgeGate(env["table"], clock=lambda: now[0], sleep=sleep)
    second = notice_reader.BridgeGate(env["table"], clock=lambda: now[0], sleep=sleep)
    for gate in (first, second, first):
        asyncio.run(gate.before(job))
    assert sum(waits) == 20.0 and max(waits) <= 10  # 10 s before each of the second and third requests
    waits.clear()
    asyncio.run(first.before(PAGE_URL))
    asyncio.run(second.before(PAGE_URL))
    assert waits == [notice_reader.MIN_INTERVAL_S]


def test_internship_notices_are_links_only_on_the_connector(env, school):
    """현장실습's robots.txt allows /index.do only: the connector refuses its notices without a request."""
    for url in ("https://internship.kw.ac.kr/home/notice/view.do?bbsSeq=689", "https://internship.kw.ac.kr/index.do",
                "https://internship.kw.ac.kr/download.do?fileSn=1"):
        with pytest.raises(ToolError):
            asyncio.run(notice_reader.read_notice(url=url))
    gate = notice_reader.BridgeGate(env["table"])
    with pytest.raises(notices.Refused, match="robots"):  # even if kw-mcp ever listed the host
        asyncio.run(gate.before("https://internship.kw.ac.kr/home/notice/view.do?bbsSeq=689"))
    assert school.requests == []


ALUMNI_POST_URL = "https://www.kwuaa.com/bbs/board.php?bo_table=notice&wr_id=86"
ALUMNI_POSTER = "https://www.kwuaa.com/data/editor/2608/thumb-2ff575866c189d75c8e21d9ea9d579ca_1787893581_0391_835x1181.jpg"


def test_alumni_posts_are_read_with_their_poster_but_never_their_files(env, school):
    """총동문회's download.php wants the session that viewed the post: the connector never asks for a file there."""
    from pathlib import Path

    school.pages[ALUMNI_POST_URL] = html((Path(__file__).parent / "fixtures" / "gnuboard_kwuaa_notice_86.html").read_text())
    school.pages[ALUMNI_POSTER] = httpx.Response(200, content=png(835, 1181))
    blocks = asyncio.run(notice_reader.read_notice(url=ALUMNI_POST_URL, images=True))
    data = json.loads(blocks[0].text)
    assert data["title"] == "2026년도 광운대학교 총동문회 장학생 선발 안내" and data["attachments"] == []
    assert "첨부 파일 2개" in data["note"] and [b.type for b in blocks].count("image") == 1
    with pytest.raises(ToolError, match="브라우저로만"):
        asyncio.run(notice_reader.read_notice(url=ALUMNI_POST_URL, attachment=1))
    assert [str(r.url) for r in school.requests] == [ALUMNI_POST_URL, ALUMNI_POSTER]  # no download.php, ever
    assert _count(env, "www.kwuaa.com")["n"] == 2


def test_small_sites_keep_their_own_daily_cap_on_the_connector(env, school):
    cap = notice_reader.cap_for("www.kwuaa.com")
    assert cap == smallboards.ALUMNI.daily_cap == 12 and notice_reader.cap_for("electric.kw.ac.kr") == notice_reader.DAILY_CAP
    assert notice_reader.HOST_CAPS == {b.host: b.daily_cap for b in smallboards.BOARDS}
    env["table"].put_item(Item={"PK": "NOTICEHOST#www.kwuaa.com", "SK": f"DAY#{_day()}", "n": cap, "next_at": 0,
                                "ttl": 2**31 - 1})
    with pytest.raises(ToolError, match="12번"):
        asyncio.run(notice_reader.read_notice(url=ALUMNI_POST_URL))
    assert school.requests == []


@pytest.mark.parametrize("state", [{"cooldown_until": 2**31 - 1}, {"disabled": True}])
def test_a_server_the_collectors_rest_is_not_read_by_the_connector(env, school, state):
    """403/429 or repeated failures cooled the collectors' gate for that server down (or a human switched it
    off): the connector leaves it alone too."""
    origin = deptboards.SERVER_E1  # electric.kw.ac.kr
    env["public"].put_item(Item={"PK": f"ORIGIN#{origin}", "SK": "STATE", **state})
    with pytest.raises(ToolError, match="쉬는 중"):
        asyncio.run(notice_reader.read_notice(url=PAGE_URL))
    assert school.requests == []
    env["public"].delete_item(Key={"PK": f"ORIGIN#{origin}", "SK": "STATE"})
    asyncio.run(notice_reader.read_notice(url=PAGE_URL))  # back to normal
    assert len(school.requests) == 1


def test_waiting_past_the_deadline_gives_up(env):
    import time

    gate = notice_reader.BridgeGate(env["table"], deadline=time.monotonic() + 1)
    env["table"].put_item(Item={"PK": "NOTICEHOST#ee.kw.ac.kr", "SK": f"DAY#{_day()}", "n": 1,
                                "next_at": int(datetime.now(UTC).timestamp() * 1000) + 60_000, "ttl": 2**31 - 1})
    with pytest.raises(notices.Refused, match="요청이 몰려"):
        asyncio.run(gate.before("https://ee.kw.ac.kr/x"))


def test_answer_stays_under_the_payload_limit(env, school):
    posters = "".join(f'<p><img src="https://www.kw.ac.kr/KWData/webeditor/2026/p{i}.png"></p>' for i in range(5))
    school.pages[PAGE_URL] = html(PAGE.replace("</div>\n</div></body>", posters + "</div>\n</div></body>"))
    for i in range(5):
        school.pages[f"https://www.kw.ac.kr/KWData/webeditor/2026/p{i}.png"] = httpx.Response(
            200, content=png(900, 1200, pad=1400 * 1024))
    blocks = asyncio.run(notice_reader.read_notice(url=PAGE_URL, images=True))
    images = [b for b in blocks if b.type == "image"]
    assert len(images) == 3  # the small poster and two of 1.4 MB: a third would pass LIMITS.images_total (3 MB)
    assert sum(len(base64.b64decode(b.data)) for b in images) <= notice_reader.LIMITS.images_total
    answer = json.dumps({"content": [b.model_dump(by_alias=True, exclude_none=True) for b in blocks]})
    assert len(answer.encode()) < notice_reader.MAX_RESPONSE_BYTES < 6 * 1024 * 1024


def test_instructions_point_school_questions_here():
    line = next(x for x in bridge.INSTRUCTIONS.splitlines() if "read_notice" in x)
    assert "search_notices" in line and "장학" in line and "학칙" not in line  # rule.kw.ac.kr is cite-only
    assert "웹 검색" in bridge.INSTRUCTIONS


def test_alumni_alias_links_are_read_from_the_sites_https_name(env, school):
    """Students paste http://dongmoon.kw.ac.kr/... (the same 총동문회 board, http only): the connector reads the
    same post from https://www.kwuaa.com, path and query kept; other hosts and tricks stay as given."""
    from pathlib import Path

    assert notice_reader._canonical("http://dongmoon.kw.ac.kr/bbs/board.php?bo_table=notice&wr_id=86") == ALUMNI_POST_URL
    assert notice_reader._canonical("https://kwuaa.com/bbs/board.php?bo_table=notice&wr_id=86#top") == ALUMNI_POST_URL
    for kept in ("https://www.kw.ac.kr/ko/life/notice.jsp", "http://user@dongmoon.kw.ac.kr/bbs/board.php?wr_id=1",
                 "http://dongmoon.kw.ac.kr:8080/bbs/board.php?wr_id=1", "http://[bad"):
        assert notice_reader._canonical(kept) == kept
    school.pages[ALUMNI_POST_URL] = html((Path(__file__).parent / "fixtures" / "gnuboard_kwuaa_notice_86.html").read_text())
    blocks = asyncio.run(notice_reader.read_notice(url="http://dongmoon.kw.ac.kr/bbs/board.php?bo_table=notice&wr_id=86"))
    assert json.loads(blocks[0].text)["title"] == "2026년도 광운대학교 총동문회 장학생 선발 안내"
    assert [str(r.url) for r in school.requests] == [ALUMNI_POST_URL]


# --- why a read was refused: a code in the request's log line ----------------------------------------------

def _why(**kwargs) -> str:
    from kwcampus import obs

    notes, token = obs.start_notes()
    try:
        with pytest.raises(ToolError):
            asyncio.run(notice_reader.read_notice(**kwargs))
    finally:
        obs._NOTES.reset(token)
    return notes["why"]


def test_every_refusal_logs_its_own_reason_code(env, school):
    """A refusal used to log "refused" or "NoticeError" whatever happened: each path now has its own code, and the
    log line carries codes and a host only, never the address or the sentence."""
    from kwcampus import obs

    assert _why(url="https://www.other-university.ac.kr/notice/1") == "off_list"
    rule_why = _why(url="https://rule.kw.ac.kr/lmxsrv/law/lawFullContent.do?SEQ=21")
    assert rule_why in ("off_list", "link_only")  # link_only once kw_mcp names the link-only sites
    assert _why(url=WIX_URL + "?lightbox=1") == "robots"
    assert _why(post_id="council-12") in ("bad_post_id", "link_only")
    assert _why(post_id="nosuch-12") == "bad_post_id"
    assert _why(url="") == "no_url"
    assert _why(url="https://electric.kw.ac.kr/community/s_notice.php?BoardMode=view&UID=404") == "http_404"
    school.pages[PAGE_URL.replace("950", "951")] = httpx.Response(200, content=b" ", headers={"Content-Type": "text/html"})
    assert _why(url=PAGE_URL.replace("950", "951")) == "empty"
    school.pages[PAGE_URL.replace("950", "952")] = html(PAGE.replace("view_file", "x"))
    assert _why(url=PAGE_URL.replace("950", "952"), attachment=1) == "no_attachment"
    assert _why(url=PAGE_URL, attachment=3) == "bad_attachment"
    env["table"].put_item(Item={"PK": "NOTICEHOST#electric.kw.ac.kr", "SK": f"DAY#{_day()}",
                                "n": notice_reader.DAILY_CAP, "next_at": 0, "ttl": 2**31 - 1})
    assert _why(url=PAGE_URL.replace("950", "953")) == "budget"
    env["public"].put_item(Item={"PK": f"ORIGIN#{deptboards.SERVER_E1}", "SK": "STATE", "cooldown_until": 2**31 - 1})
    assert _why(url=PAGE_URL.replace("950", "954")) == "resting"  # PAGE_URL itself is in the page cache now
    notes, token = obs.start_notes()
    try:
        with pytest.raises(ToolError):
            asyncio.run(notice_reader.read_notice(url="https://rule.kw.ac.kr/lmxsrv/law/lawFullContent.do?SEQ=21"))
    finally:
        obs._NOTES.reset(token)
    assert notes == {"why": rule_why, "host": "rule.kw.ac.kr"}


def test_reason_codes_for_errors_kw_mcp_raises_without_one():
    cases = {
        "학교 사이트가 제때 답하지 않았습니다. 조금 뒤 다시 시도하세요.": "timeout",
        "학교 사이트에 연결하지 못했습니다(ConnectError).": "connect",
        "학교 사이트에 오류가 났습니다(HTTP 503). 조금 뒤 다시 시도하세요.": "http_503",
        "공지 페이지가 너무 커서(4MB 초과) 읽지 않았습니다. 링크를 직접 여세요: https://x": "too_large",
        "이 공지에는 첨부 파일이 없습니다.": "no_attachment",
        "학교 사이트가 빈 페이지를 보냈습니다. 조금 뒤 다시 시도하세요.": "empty",
        "학교 사이트가 허용 목록 밖의 주소(evil.example)로 넘기려 해 따라가지 않았습니다.": "redirect_off_list",
        "시간이 부족해 학교 사이트에 요청하지 않았습니다. 다시 시도하세요.": "deadline",
        "이 글은 post_id로 주소를 알 수 없습니다. 공지 결과의 url을 주세요.": "wix_post_id",
        "안내.hwp: 암호가 걸린 파일입니다.": "unreadable_file",
        "학칙·규정 글은 읽지 않는 사이트예요. 링크를 그대로 알려 주세요(rule.kw.ac.kr).": "link_only",
    }
    for text, code in cases.items():
        assert notice_reader.reason_code(notices.NoticeError(text)) == code, text
    assert notice_reader.reason_code(notices.TooLarge("123")) == "too_large"
    assert notice_reader.reason_code(notices.Refused("x", reason="time")) == "time"
    assert notice_reader.reason_code(notices.Refused("x")) == "refused"


def test_the_off_list_refusal_names_the_connectors_tools():
    message = notice_reader._message(notices._off_list("www.other.ac.kr"), "off_list")
    assert "school_notices" not in message and "search_notices" in message
    assert "www.other.ac.kr" in message and "rule.kw.ac.kr" in message and "그대로 알려 주세요" in message
    for host in ("rule.kw.ac.kr", "internship.kw.ac.kr"):
        error = notices._off_list(host)
        assert "school_notices" not in notice_reader._message(error, notice_reader.reason_code(error))


def test_alias_hosts_of_aicon_and_the_main_site_are_read_from_their_own_names():
    for name in ("ce", "cs", "ic", "cni"):
        url = f"https://{name}.kw.ac.kr/administration/notice.php?admin_mode=read&no=5"
        assert notice_reader._canonical(url) == "https://aicon.kw.ac.kr/administration/notice.php?admin_mode=read&no=5"
    assert notice_reader._canonical("http://kw.ac.kr/ko/life/notice.jsp?BoardMode=view&DUID=1") == \
        "https://www.kw.ac.kr/ko/life/notice.jsp?BoardMode=view&DUID=1"
    for name in ("ce", "cs", "ic", "cni"):
        notices.check_url(notice_reader._canonical(f"https://{name}.kw.ac.kr/administration/notice.php?admin_mode=read&no=5"))
