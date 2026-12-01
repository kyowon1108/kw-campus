"""Department and college boards on the shared PHP board engines, one gate per server."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kwcampus import (
    aicon,
    collector,
    deptboards,
    dispatcher,
    fetch,
    politeness,
    public_data,
    routing,
    smallboards,
    wixfeeds,
    wwwboards,
)
from kwcampus.config import KST
from kwcampus.fetch import FetchResult
from kwcampus.kwnotice.redaction import REDACTION_LEVEL

FIXTURES =Path(__file__).parent / "fixtures"
# Saved from ee.kw.ac.kr/HTML/department/undergrad_info.php and law.kw.ac.kr/bulletin/notice.php on
# 2026-11-05 (public pages), cut down to a few real rows each.
EE_PAGE = (FIXTURES / "dept_ee_list.html").read_text()
LAW_PAGE = (FIXTURES / "dept_law_list.html").read_text()
# Saved from biz.kw.ac.kr/community/notice.php and sports.kw.ac.kr/community/notice.php on 2026-11-05,
# english.kw.ac.kr/new/bulletin/notice.php (EUC-KR) and chemng.kw.ac.kr/community/notice.php on
# 2026-11-06 (public pages), cut down to a few real rows each.
BIZ_PAGE = (FIXTURES / "dept_biz_list.html").read_text()
ENGLISH_RAW = (FIXTURES / "dept_english_list.html").read_bytes()
CHEMNG_PAGE = (FIXTURES / "dept_chemng_list.html").read_text()
SPORTS_PAGE = (FIXTURES / "dept_sports_list.html").read_text()
# Saved from chem.kw.ac.kr/board/department (superboard) on 2026-12-01 (public page), cut down to three real
# rows; the writer is 관리자.
CHEM_PAGE = (FIXTURES / "dept_chem_list.html").read_text()
NOW = datetime(2026, 11, 5, 3, 0, tzinfo=UTC)  # 12:00 KST
BOARD = {b.key: b for b in deptboards.BOARDS}
EE, LAW, BIZ, ENGLISH, CHEMNG, SPORTS = (BOARD[k] for k in ("ee", "law", "biz", "english", "chemng", "sports"))
E1 = tuple(b for b in deptboards.BOARDS if b.server == deptboards.SERVER_E1)


def page(html):
    def fake(url, encoding="utf-8", errors="strict"):
        return FetchResult(html, None, 200)
    return fake


def notices(table, source):
    return {i["post_id"]: i for i in table.scan()["Items"] if i["PK"] == f"SRC#{source}" and i["SK"].startswith("N#")}


def test_parse_reads_pinned_and_normal_rows():
    rows = deptboards.parse_board(EE_PAGE, EE)
    assert [(r.duid, r.pinned) for r in rows] == [
        ("646", True), ("631", True), ("640", True), ("15", True), ("627", False), ("632", False), ("628", False)]
    # 전자공학과 posts new items as pinned: the newest pinned post is far newer than the newest normal one
    assert max(r.posted_date for r in rows if r.pinned).isoformat() == "2026-11-04"
    assert max(r.posted_date for r in rows if not r.pinned).isoformat() == "2026-03-05"
    first = rows[0]
    assert first.title == "[대학혁신지원사업] 2026 광운대학교 취업박람회 개최 안내"
    assert first.category_id == "dept-ee" and first.department == "전자공학과"
    assert first.source_url == "https://ee.kw.ac.kr/HTML/department/undergrad_info.php?BoardMode=view&UID=646"
    assert EE.list_url == "https://ee.kw.ac.kr/HTML/department/undergrad_info.php?BoardMode=list&BOARD_CODE=bachelor&CURRENT_PAGE=1"


def test_columns_are_found_by_header_text():
    # 법학부: 번호/제목/등록일/작성자, and its pinned rows come without <tr>
    rows = deptboards.parse_board(LAW_PAGE, LAW)
    assert [(r.duid, r.pinned, r.posted_date.isoformat()) for r in rows] == [
        ("518", True, "2026-11-02"), ("507", True, "2026-10-08"), ("519", False, "2026-11-04"), ("515", False, "2026-10-28")]
    assert all("관리" not in r.title for r in rows)  # the writer column is not mistaken for anything


def test_titles_are_redacted():
    html = EE_PAGE.replace("수강정정기간 관련 공지", "수강정정 문의 010-1234-5678 hong@kw.ac.kr")
    title = next(r.title for r in deptboards.parse_board(html, EE) if r.duid == "632")
    assert "010-1234-5678" not in title and "hong@" not in title and "[REDACTED_PHONE]" in title


def test_euc_kr_board_decodes(monkeypatch):
    # english.kw.ac.kr serves EUC-KR and cuts long titles at a byte count: one title here ends in half a character.
    cut = "강사 모집 홍보".encode("cp949")
    raw = ENGLISH_RAW.replace(cut, cut + b"\xb0")

    class Response:
        status, headers = 200, {"Content-Type": "text/html; charset=euc-kr"}

        done = False

        def read1(self, limit):
            body, self.done = (b"" if self.done else raw), True
            return body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(fetch, "_opener", type("Opener", (), {"open": lambda self, request, timeout: Response()})())
    assert fetch.fetch_list_page(ENGLISH.list_url).block_reason == "markup"  # not UTF-8
    result = fetch.fetch_list_page(ENGLISH.list_url, encoding=ENGLISH.encoding, errors="replace")
    rows = deptboards.parse_board(result.html, ENGLISH)
    assert [(r.duid, r.pinned) for r in rows] == [("1302", False), ("1301", False), ("1300", False), ("1299", False)]
    assert rows[1].title == "[홍보] [B&Y영어학원] 강사 모집 홍보" and rows[0].department == "영어산업학과"
    assert rows[0].source_url == "https://english.kw.ac.kr/new/bulletin/notice.php?BoardMode=view&UID=1302"
    assert ENGLISH.list_url == "https://english.kw.ac.kr/new/bulletin/notice.php?BoardMode=list&BOARD_CODE=notice&CURRENT_PAGE=1"


def _opener(body):
    class Response:
        status, headers = 200, {"Content-Type": "text/html; charset=utf-8"}
        done = False

        def read1(self, limit):
            chunk, self.done = (b"" if self.done else body.encode()), True
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return type("Opener", (), {"open": lambda self, request, timeout: Response()})()


def test_challenge_markers_count_only_on_a_page_without_rows(aws, monkeypatch):
    # ingenium.kw.ac.kr's <head> loads Font Awesome from cdnjs.cloudflare.com; another site may add
    # Cloudflare Web Analytics or mention Akamai. A page that has its rows is never a challenge.
    head = ('<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.1.2/css/all.min.css" />'
            '<script defer src="https://static.cloudflareinsights.com/beacon.min.js"></script>'
            '<meta name="description" content="security check, access denied, akamai, captcha 안내">')
    monkeypatch.setattr(fetch, "_opener", _opener(EE_PAGE.replace("<head>", "<head>" + head)))
    result = fetch.fetch_list_page(BOARD["ingenium"].list_url, errors="replace")
    assert result.block_reason is None and deptboards.parse_board(result.html, BOARD["ingenium"])

    # A real challenge page has none of the board's rows: the collector names it a captcha (a hard block).
    challenge = ("<html><head><title>Just a moment...</title></head><body>"
                 "<div id='challenge-platform'></div><script>window._cf_chl_opt={cf-chl-opt}</script></body></html>")
    assert fetch.is_challenge(challenge) and fetch.empty_reason(challenge) == "captcha"
    assert fetch.empty_reason("<html><body>새 디자인</body></html>") == "no_rows"
    monkeypatch.setattr(deptboards, "BOARDS", (BOARD["ingenium"],))
    out = deptboards.collect(NOW, aws["public"], fetch=page(challenge))[deptboards.SERVER_E3]
    assert out == {"status": "blocked", "board": "ingenium", "reason": "captcha"}
    assert politeness.acquire(aws["public"], deptboards.SERVER_E3, NOW + timedelta(minutes=20),
                              daily_cap=deptboards.DAILY_CAP).reason == "cooldown"


def test_numbers_with_commas_are_normal_rows():
    # 경영대학: 65 pinned rows, then normal rows numbered "2,175"
    rows = deptboards.parse_board(BIZ_PAGE, BIZ)
    assert [(r.duid, r.pinned) for r in rows] == [
        ("2551", True), ("2550", True), ("2539", True), ("2545", False), ("2509", False)]
    assert rows[4].title == "[취업] [비알코리아x파리크라상x삼립] 2026년 하반기 대졸 신입 공채 (~10/14까지)"
    assert BIZ.list_url == "https://biz.kw.ac.kr/community/notice.php?BoardMode=list&BOARD_CODE=note&CURRENT_PAGE=1"


def test_b_group_boards_read_admin_mode_links():
    sports = deptboards.parse_board(SPORTS_PAGE, SPORTS)
    assert [(r.duid, r.pinned, r.posted_date.isoformat()) for r in sports] == [
        ("68", True, "2026-05-27"), ("67", True, "2025-11-24"), ("69", False, "2026-08-24"), ("66", False, "2025-08-22")]
    assert sports[0].title == "2026학년도 2학기 성적우수 및 프론티어장학금 신청 안내"
    assert sports[0].source_url == "https://sports.kw.ac.kr/community/notice.php?admin_mode=read&no=68"
    chemng = deptboards.parse_board(CHEMNG_PAGE, CHEMNG)  # table.board-list, 작성일
    assert [(r.duid, r.pinned) for r in chemng] == [("78", False), ("77", False), ("76", False)]
    assert chemng[0].department == "화학공학과" and chemng[0].category_id == "dept-chemng"
    assert CHEMNG.list_url == "https://chemng.kw.ac.kr/community/notice.php"
    assert deptboards.parse_board(EE_PAGE, SPORTS) == [] and deptboards.parse_board(SPORTS_PAGE, EE) == []


def test_every_new_board_is_a_department_category():
    for b in deptboards.BOARDS:
        assert routing.CATEGORY_LABEL[b.category_id] == b.name
        if b.office:  # a school office's or program's own board: a channel of its own, never 학과
            assert b.category_id == f"office-{b.key}" and routing.channel_for(b.category_id) != "department"
        else:
            assert b.category_id == f"dept-{b.key}" and routing.channel_for(b.category_id) == "department"
    assert len({b.key for b in deptboards.BOARDS}) == len(deptboards.BOARDS)
    assert {b.key for b in deptboards.BOARDS}.isdisjoint({f.key for f in wixfeeds.FEEDS} | {"aicon"})
    assert all(b.key.isascii() and b.key.isalpha() and b.key.islower() for b in deptboards.BOARDS)  # kw-mcp's post ids


def test_the_request_budget_in_the_docstring_counts_the_boards_in_boards():
    """The module docstring's budget table (E1 12 boards ...) is written by hand: it must match BOARDS."""
    servers = {f"E{i}": getattr(deptboards, f"SERVER_E{i}") for i in range(1, 6)}
    table = dict(re.findall(r"^  (E\d)\s+(\d+) boards?", deptboards.__doc__, re.MULTILINE))
    assert set(table) == set(servers)
    assert {e: int(n) for e, n in table.items()} == {
        e: sum(b.server == server for b in deptboards.BOARDS) for e, server in servers.items()}


# Saved from each board's list page on 2026-11-07 (public pages, the URL list_url asks for; job.kw.ac.kr
# has no BOARD_CODE), cut down to a few real rows each; writers are 관리자 or masked by the sites.
NEW_BOARDS = {  # key -> (pinned and normal rows as (uid, pinned, date), first title)
    "career": ([("12631", True, "2026-11-05"), ("12624", True, "2026-11-04"), ("12599", False, "2026-10-29"),
                ("12593", False, "2026-10-28")], "[캠퍼스리크루팅] 2026년 하반기 남해화학 채용설명회_11/9"),
    "startup": ([("474", True, "2026-11-05"), ("473", True, "2026-11-05"), ("466", False, "2026-10-22"),
                 ("463", False, "2026-10-21")], "[동대문문화재단] 「회사는 영원하지 않다, '홀로서기'를 준비할 때!」 특강 홍보"),
    "electricjob": ([("901", True, "2026-11-04"), ("862", True, "2026-08-31"), ("891", False, "2026-10-06"),
                     ("887", False, "2026-09-30")], "2026 광운대학교 취업박람회 개최 안내"),
    # pinned rows served as loose cells without <tr>, like 법학부
    "kwiie": ([("155", True, "2026-08-28"), ("127", True, "2025-07-08"), ("168", False, "2026-11-05"),
               ("166", False, "2026-10-27")],
              "⭐2026 겨울학기 정규과정 온라인 접수 안내 / 2026 Winter Regular Course online application guide"),
    # every pinned row comes again as a numbered row: read once, as pinned
    "humanrights": ([("29", True, "2026-10-16"), ("26", True, "2026-05-12"), ("28", False, "2026-09-08"),
                     ("27", False, "2026-07-30")],
                    "[인권센터 특강 - 기프티콘 제공] 보내기 전에 10초! : AI · SNS시대, 나와 타인의 디지털 경계를 지키는 법 New"),
    "oia": ([("1022", True, "2026-11-06"), ("1006", True, "2026-09-22"), ("1010", False, "2026-10-07"),
             ("1009", False, "2026-10-06")], "2026-2 글로벌 외국인 잡페어 안내"),
    # 8 columns (연구소명, 연구소장, 설립일 left empty): the title and date are found by their headers
    "grad": ([("71015", True, "2026-09-29"), ("71011", True, "2026-09-15"), ("71019", False, "2026-10-21"),
              ("71014", False, "2026-09-17")], "[졸업] 2026학년도 2학기 석사과정 학위논문 제출 면제 신청 안내"),
    "liberal": ([("100", True, "2026-11-05"), ("97", True, "2026-10-01"), ("88", False, "2026-06-04"),
                 ("86", False, "2026-05-27")], "[경력개발팀]2026 광운대학교 취업박람회 개최 안내"),
    "semi": ([("525", True, "2026-09-11"), ("389", True, "2026-05-26"), ("548", False, "2026-10-27"),
              ("542", False, "2026-10-13")], "이수활동 및 증서 자동 발신 기능 안내"),
    "huss": ([("332", True, "2026-11-05"), ("331", True, "2026-11-02"), ("318", False, "2026-10-06"),
              ("316", False, "2026-09-28")],
             "2026학년도 동계 계절학기 인문사회융합인재양성사업단 학점 교류 안내(국립순천대, 전주대)"),
    "inno": ([("141", False, "2026-11-05"), ("140", False, "2026-11-04"), ("136", False, "2026-10-16")],
             "[모집] 대학혁신지원사업 참여학생 사례영상 경진대회(총괄협의회)"),
}


def test_the_boards_added_in_1_2_parse_with_the_a_group_reader():
    assert set(NEW_BOARDS) <= set(BOARD)
    for key, (expected, title) in NEW_BOARDS.items():
        board = BOARD[key]
        rows = deptboards.parse_board((FIXTURES / f"dept_{key}_list.html").read_text(), board)
        assert [(r.duid, r.pinned, r.posted_date.isoformat()) for r in rows] == expected, key
        assert rows[0].title == title and rows[0].department == board.department, key
        assert rows[0].category_id == board.category_id and rows[0].source_url == board.post_url(expected[0][0]), key
        assert board.post_url("7") == f"https://{board.host}{board.path}?BoardMode=view&UID=7"
        assert politeness.robots_allows(board.list_url), key
    assert BOARD["career"].list_url == "https://job.kw.ac.kr/community/notice.php"  # no BOARD_CODE: pages by ?tpage=
    assert BOARD["oia"].list_url == "https://oia.kw.ac.kr/campus/notice.php?BoardMode=list&BOARD_CODE=note&CURRENT_PAGE=1"
    job = BOARD["electricjob"]  # its own label in the category list, 전기공학과's notices all the same
    assert (job.name, job.department, job.category_id) == ("전기공학과 취업", "전기공학과", "dept-electricjob")
    assert routing.CATEGORY_LABEL["dept-electricjob"] == "전기공학과 취업" and BOARD["ee"].department == "전자공학과"
    assert {b.server for b in (BOARD["semi"], BOARD["huss"], BOARD["inno"], BOARD["liberal"])} == {deptboards.SERVER_E3}
    assert {b.server for b in (BOARD["kwiie"], BOARD["humanrights"], BOARD["oia"], BOARD["grad"])} == {deptboards.SERVER_E2}
    assert {b.server for b in (BOARD["career"], BOARD["startup"], BOARD["electricjob"])} == {deptboards.SERVER_E1}


def test_kwsee_reads_with_the_a_group_and_chem_with_the_superboard_reader():
    # Saved from kwsee.kw.ac.kr/notice/notice.php on 2026-12-01 (public page; the writer is 교학팀).
    kwsee, chem = BOARD["kwsee"], BOARD["chem"]
    rows = deptboards.parse_board((FIXTURES / "dept_kwsee_list.html").read_text(), kwsee)
    assert [(r.duid, r.pinned, r.posted_date.isoformat()) for r in rows] == [
        ("1897", False, "2024-07-11"), ("1895", False, "2024-04-13"), ("1894", False, "2024-04-05")]
    assert rows[0].title == "2024학년도 참빛인재대학 학습경험인정제 신청 안내" and rows[0].department == "스마트전기전자학과"
    assert rows[0].source_url == "https://kwsee.kw.ac.kr/notice/notice.php?BoardMode=view&UID=1897"
    assert kwsee.list_url == "https://kwsee.kw.ac.kr/notice/notice.php?BoardMode=list&BOARD_CODE=notice&CURRENT_PAGE=1"
    assert kwsee.server == deptboards.SERVER_E3 and routing.topic_for(kwsee.category_id) == "kwlife"

    rows = deptboards.parse_board(CHEM_PAGE, chem)  # table.list_tbl, 작성일 "24.02.12", links by idx
    assert [(r.duid, r.pinned, r.posted_date.isoformat()) for r in rows] == [
        ("18", False, "2024-02-12"), ("17", False, "2023-12-26"), ("16", False, "2023-10-06")]
    assert rows[0].title == "외국계기업과 함께하는 위셋 글로벌 멘토링 참여자 모집 안내" and rows[0].department == "화학과"
    assert rows[0].source_url == "https://chem.kw.ac.kr/board/department?viewMode=view&idx=18"
    assert chem.list_url == "https://chem.kw.ac.kr/board/department" and rows[0].category_id == "dept-chem"
    assert chem.server == deptboards.SERVER_E5 and routing.topic_for(chem.category_id) == "natsci"
    assert politeness.robots_allows(kwsee.list_url) and politeness.robots_allows(chem.list_url)
    assert deptboards.parse_board(CHEM_PAGE, EE) == [] and deptboards.parse_board(EE_PAGE, chem) == []


def test_the_electric_job_board_stays_with_electric_engineering(aws, monkeypatch):
    job = BOARD["electricjob"]
    monkeypatch.setattr(deptboards, "BOARDS", (job,))
    table = aws["public"]
    deptboards.collect(NOW, table, fetch=page((FIXTURES / "dept_electricjob_list.html").read_text()))
    assert {i["department"] for i in notices(table, "dept-electricjob").values()} == {"전기공학과"}
    public_data.clear_cache()
    row = public_data.get(table, "dept-electricjob-901")
    assert (row["category"], row["department"]) == ("전기공학과 취업", "전기공학과")
    assert public_data.resolve_category("전기공학과") == {"dept-electric", "dept-electricjob"}
    assert public_data.resolve_category("전기공학과 취업") == {"dept-electricjob"}
    assert public_data.valid_labels().count("전기공학과") == 1 and "전기공학과 취업" in public_data.valid_labels()


def test_an_office_board_seeds_and_announces_in_its_own_channel(aws, monkeypatch):
    oia = BOARD["oia"]
    monkeypatch.setattr(deptboards, "BOARDS", (oia,))
    table, html = aws["public"], (FIXTURES / "dept_oia_list.html").read_text()
    first = deptboards.collect(NOW, table, fetch=page(html))[deptboards.SERVER_E2]
    assert first["board"] == "oia" and first["seed_run"] is True and first["inserted"] == 4
    newer = html.replace("UID=1010&", "UID=1030&").replace("2026-10-07", "2026-11-05")
    deptboards.collect(NOW + timedelta(minutes=20), table, fetch=page(newer))
    new = notices(table, "dept-oia")["1030"]
    assert new["seed"] is False and new["category_id"] == "office-oia" and new["department"] == "국제처 유학생"
    assert routing.channel_for(new["category_id"]) == "international" and not routing.urgent_source("office-oia")
    public_data.clear_cache()
    assert "dept-oia-1030" in {r["post_id"] for r in public_data.latest(table, "유학생", 50)}
    assert {r["category"] for r in public_data.latest(table, "국제처", 50)} == {"국제처 유학생"}
    assert public_data.latest(table, "학과", 50) == []  # not a department board


def test_seeds_quietly_then_treats_higher_uids_as_new(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", (EE,))
    table = aws["public"]
    first = deptboards.collect(NOW, table, fetch=page(EE_PAGE))
    assert first == {deptboards.SERVER_E1: {"status": "ok", "board": "ee", "rows": 7, "seed_run": True,
                                            "inserted": 7, "updated": 0, "unchanged": 0}}
    assert all(i["seed"] for i in notices(table, "dept-ee").values())

    # A new post arrives pinned at the top; an old post never seen before slides back onto page 1.
    later = (EE_PAGE.replace("UID=646&", "UID=647&").replace("2026 광운대학교 취업박람회", "새 고정 공지")
             .replace("UID=628&", "UID=600&"))
    second = deptboards.collect(NOW + timedelta(minutes=20), table, fetch=page(later))
    assert second[deptboards.SERVER_E1]["inserted"] == 2 and second[deptboards.SERVER_E1]["seed_run"] is False
    rows = notices(table, "dept-ee")
    assert rows["647"]["seed"] is False and rows["647"]["pinned"] is True
    assert rows["600"]["seed"] is True  # below the highest UID seen: stored quietly, no alert

    def stream(item):
        return {"eventName": "INSERT", "dynamodb": {"NewImage": {
            "PK": {"S": item["PK"]}, "SK": {"S": item["SK"]}, "category_id": {"S": item["category_id"]},
            "seed": {"BOOL": item["seed"]}, "pinned": {"BOOL": item["pinned"]}, "posted_date": {"S": item["posted_date"]}}}}

    jobs = dispatcher.jobs_for([stream(rows["647"]), stream(rows["600"])], NOW.date())
    assert [(j["key"]["SK"], j["channel"]) for j in jobs] == [("N#647", "department")]


def test_b_group_board_seeds_then_finds_new_posts_by_number(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", (SPORTS,))
    table = aws["public"]
    first = deptboards.collect(NOW, table, fetch=page(SPORTS_PAGE))[deptboards.SERVER_E4]
    assert first["board"] == "sports" and first["seed_run"] is True and first["inserted"] == 4
    later = SPORTS_PAGE.replace("no=69&", "no=70&").replace("3분기 운동건강센터", "4분기 운동건강센터")
    second = deptboards.collect(NOW + timedelta(minutes=20), table, fetch=page(later))[deptboards.SERVER_E4]
    assert second["inserted"] == 1
    new = notices(table, "dept-sports")["70"]
    assert new["seed"] is False and new["url"] == "https://sports.kw.ac.kr/community/notice.php?admin_mode=read&no=70"


def test_one_request_to_the_server_per_run_round_robin(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", E1)
    table, calls = aws["public"], []

    def fake(url, encoding="utf-8", errors="strict"):
        calls.append(url)
        return FetchResult(EE_PAGE, None, 200)

    deptboards.collect(NOW, table, fetch=fake)
    again = deptboards.collect(NOW + timedelta(seconds=5), table, fetch=fake)  # a second request in the same run
    assert again == {deptboards.SERVER_E1: {"status": "skipped", "reason": "too_soon"}}
    assert calls == [deptboards.BOARDS[0].list_url]
    for run in range(1, len(deptboards.BOARDS) + 1):
        deptboards.collect(NOW + timedelta(minutes=20 * run), table, fetch=fake)
    assert calls == [b.list_url for b in deptboards.BOARDS] + [deptboards.BOARDS[0].list_url]
    origins = {i["PK"] for i in table.scan()["Items"] if i["PK"].startswith("ORIGIN#")}
    assert origins == {f"ORIGIN#{deptboards.SERVER_E1}"}  # one gate for all the host names


def test_each_server_gets_one_request_a_run_and_its_own_round(aws):
    table, calls = aws["public"], []

    pages = {"A": EE_PAGE, "B": SPORTS_PAGE, "C": CHEM_PAGE}
    group = {b.list_url: b.group for b in deptboards.BOARDS}

    def fake(url, encoding="utf-8", errors="strict"):
        calls.append(url)
        return FetchResult(pages[group[url]], None, 200)

    rounds = {s: [b for b in deptboards.BOARDS if b.server == s] for s in dict.fromkeys(b.server for b in deptboards.BOARDS)}
    assert {s: len(r) for s, r in rounds.items()} == {  # the budget in deptboards' docstring
        deptboards.SERVER_E1: 12, deptboards.SERVER_E2: 11, deptboards.SERVER_E3: 10, deptboards.SERVER_E4: 2,
        deptboards.SERVER_E5: 1}
    for run in range(8):
        out = deptboards.collect(NOW + timedelta(minutes=20 * run), table, fetch=fake)
        assert {s: r["status"] for s, r in out.items()} == dict.fromkeys(rounds, "ok")
        assert len(calls) == len(rounds) * (run + 1)  # one request to each server, never two to one
    for boards in rounds.values():  # least recently checked first: every board once per round
        urls = {b.list_url for b in boards}
        assert [u for u in calls if u in urls] == [boards[i % len(boards)].list_url for i in range(8)]
    origins = {i["PK"] for i in table.scan()["Items"] if i["PK"].startswith("ORIGIN#")}
    assert origins == {f"ORIGIN#{s}" for s in rounds}


def test_daily_cap_per_server(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", E1)
    table = aws["public"]
    today = NOW.astimezone(KST).strftime("%Y-%m-%d")
    table.put_item(Item={"PK": f"ORIGIN#{deptboards.SERVER_E1}", "SK": "STATE", "day": today,
                         "day_count": deptboards.DAILY_CAP, "ver": 1})
    calls = []
    out = deptboards.collect(NOW, table, fetch=lambda url, **kw: calls.append(url))
    assert out == {deptboards.SERVER_E1: {"status": "skipped", "reason": "daily_cap"}} and calls == []
    tomorrow = politeness.acquire(table, deptboards.SERVER_E1, NOW + timedelta(days=1), daily_cap=deptboards.DAILY_CAP)
    assert tomorrow.granted


def test_a_block_cools_down_every_board_on_the_server(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", E1)
    table, calls = aws["public"], []
    blocked = deptboards.collect(NOW, table, fetch=lambda url, **kw: FetchResult(None, "rate_limit", 429))
    assert blocked == {deptboards.SERVER_E1: {"status": "blocked", "board": "ei", "reason": "rate_limit"}}
    later = deptboards.collect(NOW + timedelta(minutes=20), table, fetch=lambda url, **kw: calls.append(url))
    assert later[deptboards.SERVER_E1]["reason"] == "cooldown" and calls == []
    after = deptboards.collect(NOW + timedelta(minutes=40), table, fetch=page(EE_PAGE))
    assert after[deptboards.SERVER_E1]["board"] == "ee"  # the blocked board waits for its next turn


def test_department_posts_are_searchable_with_distinct_ids(aws):
    table = aws["public"]
    deptboards.collect(NOW, table, fetch=page(EE_PAGE))  # ei (and chss, kwlife on E2, E3)
    deptboards.collect(NOW + timedelta(minutes=20), table, fetch=page(EE_PAGE))  # ee, same UIDs
    public_data.clear_cache()
    ei = public_data.latest(table, "전자정보공과대학", 50)
    ee = public_data.search(table, "전자공학과 수강", None, None, 50)
    assert ei and {r["department"] for r in ei} == {"전자정보공과대학"}
    assert ee and {r["category"] for r in ee} == {"전자공학과"} and all(r["post_id"].startswith("dept-ee-") for r in ee)
    assert public_data.get(table, "dept-ei-646")["department"] == "전자정보공과대학"
    assert public_data.get(table, "dept-ee-646")["department"] == "전자공학과"
    assert public_data.category_id("전정대") == "dept-ei" and public_data.category_id("인사대") == "dept-chss"
    assert {r["category"] for r in public_data.latest(table, "참빛", 50)} == {"참빛인재대학"}
    assert public_data.get(table, "dept-chss-646")["department"] == "인문사회과학대학"
    counts = {c["category_id"]: c["count"] for c in public_data.categories(table)}
    assert counts["dept-ei"] == counts["dept-ee"] == counts["dept-chss"] == 7 and counts["dept-semicon"] == 0


def test_handler_runs_the_main_board_first_and_isolates_each_collector(aws, monkeypatch):
    aws["ssm"].put_parameter(Name="/kw/collector/enabled", Value="true", Type="String")
    order = []

    def main(now, table, **kw):
        order.append("main")
        return {"status": "ok"}

    def failing(name):
        def collect(now, table, **kw):
            order.append(name)
            raise RuntimeError(f"{name} down")
        return collect

    def not_due(name):
        def collect(now, table, **kw):
            order.append(name)
            return {"status": "not_due"}
        return collect

    monkeypatch.setattr(collector, "run", main)
    monkeypatch.setattr(aicon, "collect", failing("aicon"))
    monkeypatch.setattr(deptboards, "collect", failing("dept"))
    monkeypatch.setattr(wixfeeds, "collect", not_due("wix"))
    monkeypatch.setattr(smallboards, "collect", not_due("small"))
    monkeypatch.setattr(wwwboards, "collect", not_due("www"))
    monkeypatch.setattr(collector.boto3, "resource", lambda name: type("R", (), {"Table": lambda self, n: aws["public"]})())
    assert collector.handler({}, None) == {"status": "ok", "aicon": {"status": "error"}, "dept": {"status": "error"},
                                           "wix": {"status": "not_due"}, "small": {"status": "not_due"},
                                           "www": {"status": "not_due"}}
    assert order == ["main", "aicon", "dept", "wix", "small", "www"]  # www last: it may wait out its 60 s gap


def test_a_changed_page_does_not_hold_up_the_other_boards(aws):
    table = aws["public"]
    out = deptboards.collect(NOW, table, fetch=page("<html><body>새 디자인</body></html>"))
    assert next(iter(out.values()))["status"] == "no_rows"
    later = NOW + timedelta(minutes=20)
    assert politeness.acquire(table, EE.server, later, daily_cap=deptboards.DAILY_CAP).granted  # no cooldown


def test_a_whole_round_of_empty_pages_backs_the_server_off(aws):
    table = aws["public"]
    empty = page("<html><body>점검 중</body></html>")
    at = NOW
    servers = [b for b in deptboards.BOARDS if b.server == EE.server]
    for _ in servers:
        deptboards.collect(at, table, fetch=empty)
        at += timedelta(minutes=20)
    assert not politeness.acquire(table, EE.server, at, daily_cap=deptboards.DAILY_CAP).granted  # cooling down


def test_one_broken_board_does_not_cool_the_server_down(aws, monkeypatch):
    # 화학공학과 moved its list page: a redirect, then 404s. 스포츠융합과학과 on the same server goes on.
    monkeypatch.setattr(deptboards, "BOARDS", (CHEMNG, SPORTS))
    table, calls = aws["public"], []

    def fake(url, **kw):
        calls.append(url)
        return FetchResult(None, "redirect", 302) if url == CHEMNG.list_url else FetchResult(SPORTS_PAGE, None, 200)

    at = NOW
    for _ in range(6):
        deptboards.collect(at, table, fetch=fake)
        at += timedelta(minutes=20)
    assert calls[:2] == [CHEMNG.list_url, SPORTS.list_url]
    assert calls.count(CHEMNG.list_url) == 1 and calls.count(SPORTS.list_url) == 5  # chemng waits 2 h
    gate = politeness.state(table, deptboards.SERVER_E4)
    assert not gate.get("cooldown_until") and not gate.get("disabled")
    chemng = table.get_item(Key={"PK": "SRC#dept-chemng", "SK": "STATE"})["Item"]
    assert chemng["fails"] == 1 and chemng["last_fail"] == "redirect"


def test_transient_failures_never_switch_a_server_off(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", (CHEMNG, SPORTS))
    table, at = aws["public"], NOW
    for _ in range(12):  # E4 unreachable for four hours
        deptboards.collect(at, table, fetch=lambda url, **kw: FetchResult(None, "transport_failure", 0))
        at += timedelta(minutes=20)
    assert not politeness.state(table, deptboards.SERVER_E4).get("disabled")
    at += timedelta(hours=6)
    assert deptboards.collect(at, table, fetch=page(SPORTS_PAGE))[deptboards.SERVER_E4]["status"] == "ok"


def test_new_posts_by_date_even_below_the_highest_number(aws, monkeypatch):
    # A row whose date cell failed to parse once (UID 700) while a higher one (701) went in.
    monkeypatch.setattr(deptboards, "BOARDS", (EE,))
    table = aws["public"]
    deptboards.collect(NOW, table, fetch=page(EE_PAGE))  # seed
    first = EE_PAGE.replace("UID=646&", "UID=701&")
    deptboards.collect(NOW + timedelta(minutes=20), table, fetch=page(first))
    second = first.replace("UID=628&", "UID=700&").replace("2026-02-25", "2026-11-05")
    deptboards.collect(NOW + timedelta(minutes=40), table, fetch=page(second))
    rows = notices(table, "dept-ee")
    assert rows["701"]["seed"] is False and rows["700"]["seed"] is False  # posted today: announced


def test_a_renumbered_board_is_logged_and_rebased(aws, monkeypatch, capsys):
    monkeypatch.setattr(deptboards, "BOARDS", (SPORTS,))
    table = aws["public"]
    deptboards.collect(NOW, table, fetch=page(SPORTS_PAGE))  # numbers up to 69
    renumbered = (SPORTS_PAGE.replace("no=69&", "no=9&").replace("no=68&", "no=8&").replace("no=67&", "no=7&")
                  .replace("no=66&", "no=6&").replace("2026-08-24", "2026-11-04"))
    capsys.readouterr()
    deptboards.collect(NOW + timedelta(minutes=40), table, fetch=page(renumbered))
    out = capsys.readouterr().out
    assert '"dept_uid_regressed"' in out and '"UidRegressed": 1' in out
    assert table.get_item(Key={"PK": "SRC#dept-sports", "SK": "STATE"})["Item"]["max_uid"] == 9
    rows = notices(table, "dept-sports")
    assert rows["9"]["seed"] is False and rows["6"]["seed"] is True  # new post vs. an old one renumbered


def test_a_reposted_pinned_post_refreshes_its_date_and_ttl(aws, monkeypatch):
    # 전자공학과 re-uses UID 631 each term: new title, new 등록일.
    monkeypatch.setattr(deptboards, "BOARDS", (EE,))
    table = aws["public"]
    deptboards.collect(NOW, table, fetch=page(EE_PAGE))
    before = notices(table, "dept-ee")["631"]
    assert before["norm_v"] == REDACTION_LEVEL and before["title_key"]
    reposted = EE_PAGE.replace("2026-2학기", "2027-1학기").replace("2026-09-04", "2026-11-09")
    later = NOW + timedelta(days=10)
    out = deptboards.collect(later, table, fetch=page(reposted))[deptboards.SERVER_E1]
    assert out["updated"] == 1
    after = notices(table, "dept-ee")["631"]
    assert after["posted_date"] == after["updated_date"] == "2026-11-09" and int(after["ttl"]) > int(before["ttl"])
    assert after["title"] != before["title"] and after["norm_v"] == REDACTION_LEVEL


def test_one_servers_error_does_not_cost_the_others_their_turn(aws, monkeypatch):
    calls = []

    def fake(url, **kw):
        calls.append(url)
        if "ei.kw.ac.kr" in url:
            raise RuntimeError("throttled")
        if "chem.kw.ac.kr" in url:
            return FetchResult(CHEM_PAGE, None, 200)
        return FetchResult(EE_PAGE if "BoardMode=list" in url else SPORTS_PAGE, None, 200)

    out = deptboards.collect(NOW, aws["public"], fetch=fake)
    assert out[deptboards.SERVER_E1] == {"status": "error"}
    assert {s: r["status"] for s, r in out.items() if s != deptboards.SERVER_E1} == dict.fromkeys(
        (deptboards.SERVER_E2, deptboards.SERVER_E3, deptboards.SERVER_E4, deptboards.SERVER_E5), "ok")


def test_the_gate_counts_from_each_request_not_the_runs_start(aws, monkeypatch):
    monkeypatch.setattr(deptboards, "BOARDS", (SPORTS,))
    table = aws["public"]
    deptboards.collect(NOW, table, fetch=page(SPORTS_PAGE), clock=lambda: NOW + timedelta(seconds=90))
    assert int(politeness.state(table, deptboards.SERVER_E4)["next_at"]) == int((NOW + timedelta(seconds=150)).timestamp())
    late = deptboards.collect(NOW, table, fetch=page(SPORTS_PAGE), time_left=lambda: 20)
    assert late[deptboards.SERVER_E4] == {"status": "skipped", "reason": "no_time"}
