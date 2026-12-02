"""What the public MCP and JSON API serve: categories, FAQ, expiry, masking, cross-posts, sources, order."""

import time
from datetime import date
from decimal import Decimal

import pytest

from kwcampus import public_data

TODAY = "2026-11-05"


def put(table, source, post_id, title, category, posted=TODAY, **extra):
    table.put_item(Item={"PK": f"SRC#{source}", "SK": f"N#{post_id}", "source": source, "post_id": str(post_id),
                         "title": title, "category_id": category, "department": "교육지원팀", "posted_date": posted,
                         "updated_date": posted, "pinned": False, "seed": False, "content_hash": "x",
                         "url": f"https://example.kw.ac.kr/{post_id}", **extra})


@pytest.fixture
def table(aws):
    public_data.clear_cache()
    yield aws["public"]
    public_data.clear_cache()


def ids(rows):
    return [r["post_id"] for r in rows]


def test_unknown_category_is_an_error_not_everything(table):
    put(table, "kw-notice", 1, "도서관 휴관 안내", "general")
    with pytest.raises(public_data.UnknownCategory) as caught:
        public_data.latest(table, "급식")
    assert caught.value.as_dict()["error"] == "unknown_category" and "학사" in caught.value.as_dict()["valid"]
    with pytest.raises(public_data.UnknownCategory):
        public_data.search(table, "휴관", "없는분류")


def test_aliases_and_parts_of_labels():
    r = public_data.resolve_category
    assert r("장학금") == r("장학") == r("등록/장학") == {"registration-scholarship"}
    assert r("취업관련") == r("채용") == r("취업") == {"job"}
    assert r("건축") == {"dept-archi", "dept-architecture"}
    assert r("학과") == public_data.DEPARTMENT_IDS and "dept-aicon" in r("학과") and "dept-ee" in r("학과")
    assert r("학사공지") == {"academic"} and r(None) is None and r("  ") is None
    assert public_data.category_id("전정대") == "dept-ei" and public_data.category_id("건축") is None


def test_faq_is_left_out_of_latest_unless_asked(table):
    put(table, "kw-notice", 1, "수강신청 안내", "academic")
    put(table, "kw-faq", 2, "수강신청 FAQ", "faq")
    assert ids(public_data.latest(table)) == ["1"]
    assert ids(public_data.search(table, "")) == ["1"]  # the bridge's "new notices" ask with no words
    assert ids(public_data.latest(table, "FAQ")) == ["kw-faq-2"]
    assert set(ids(public_data.search(table, "수강신청"))) == {"1", "kw-faq-2"}


def test_expired_and_removed_items_are_not_served(table):
    put(table, "kw-notice", 1, "지난 공지", "general", ttl=int(time.time()) - 60)
    put(table, "kw-notice", 2, "내린 공지", "general", removed=True)
    put(table, "kw-notice", 3, "살아 있는 공지", "general", ttl=int(time.time()) + 86400)
    assert ids(public_data.latest(table)) == ["3"] and public_data.get(table, "1") is None


def test_titles_are_masked_again_on_the_way_out(table):
    put(table, "dept-ee", 9, "[축하] 전자공학과 홍길동 학생 수상 (010.1234.5678)", "dept-ee")  # stored before v2
    row = public_data.get(table, "dept-ee-9")
    assert row["title"] == "[축하] 전자공학과 [REDACTED_NAME] 학생 수상 ([REDACTED_PHONE])"
    assert public_data.search(table, "홍길동") == []
    assert set(row) == {"post_id", "title", "category", "category_id", "department", "posted_date",
                        "updated_date", "pinned", "url"}


def test_cross_posts_fold_into_one(table):
    title = "[대학혁신지원사업] 2026 광운대학교 취업박람회 개최 안내"
    put(table, "kw-job", 53606, title, "job", "2026-11-04", first_seen=3)
    put(table, "dept-ee", 646, title, "dept-ee", "2026-11-04", first_seen=2)
    put(table, "dept-law", 519, "[대학혁신지원사업] 2026 광운대학교 취업박람회 개최 안내!", "dept-law", "2026-11-03")
    put(table, "kw-notice", 1, "도서관 휴관 안내", "general", "2026-11-02")
    rows = public_data.latest(table, None, 10)
    assert ids(rows) == ["kw-job-53606", "1"] and rows[0]["also"] == ["dept-ee-646", "dept-law-519"]
    assert [b["category"] for b in rows[0]["also_boards"]] == ["전자공학과", "법학부"]  # each copy's board
    assert ids(public_data.latest(table, "학과", 10)) == ["dept-ee-646"]
    assert ids(public_data.latest(table, "법학부", 10)) == ["dept-law-519"]  # each department still finds its own


def test_sources_filter_applies_before_the_limit(table):
    for n in range(40):  # a busy day on the department boards
        put(table, "dept-ee", 700 + n, f"전자공학과 공지 {n}", "dept-ee", first_seen=100 + n)
    put(table, "kw-notice", 55001, "11/7 새빛관 정전 안내", "facilities", "2026-11-03", first_seen=5)
    rows = public_data.search(table, "", None, date(2026, 11, 2), 5, sources=("kw-notice",))
    assert ids(rows) == ["55001"]
    assert ids(public_data.latest(table, None, 1, sources=["kw-notice"])) == ["55001"]
    assert len(public_data.latest(table, None, 50)) == 41  # no sources: as before


def test_same_day_order_is_first_seen_then_number(table):
    put(table, "dept-ee", 900, "학과 공지", "dept-ee", first_seen=10)
    put(table, "kw-notice", 55002, "메인 공지 나중", "general", first_seen=20)
    put(table, "kw-notice", 55001, "메인 공지 먼저", "general", first_seen=20)
    put(table, "aicon", 3517, "위젯 공지", "dept-aicon", "2026-11-04", first_seen=30)
    assert ids(public_data.latest(table, None, 10)) == ["55002", "55001", "dept-ee-900", "aicon-3517"]


def test_a_department_without_a_board_reads_its_colleges_board():
    r, d = public_data.resolve_category, public_data.departments_of
    assert r("정보융합학부") == r("정보 융합 학부") == r("정보융합학부 공지") == {"dept-aicon"}
    assert d("정보융합학부") == d("정보 융합 학부") == d("인공지능융합대학 정보융합학부") == {"정보융합학부"}
    assert r("국제통상학부") == r("경영학부") == {"dept-biz"} and d("경영학부") == {"경영학부"}
    # a department with its own board, a college, a word that names no department: no department filter
    assert r("전자공학과") == {"dept-ee"} and r("자율전공학부") == {"dept-liberal"}
    for value in ("전자공학과", "자율전공학부", "인공지능융합대학", "학과", None):
        assert d(value) == set(), value
    # two departments of one college: both filter the college board (not the whole board)
    assert r("정보융합학부 로봇학부") == {"dept-aicon"} and d("정보융합학부 로봇학부") == {"정보융합학부", "로봇학부"}
    with pytest.raises(public_data.UnknownCategory):
        r("없는학부")
    with pytest.raises(public_data.UnknownCategory):  # two colleges' boards: refused, never mixed
        r("정보융합학부 경영학부")


def test_a_departments_view_of_its_college_board(table):
    put(table, "aicon", 3524, "졸업작품 발표회 안내", "dept-aicon", "2026-11-04", department="정보융합학부")
    put(table, "aicon", 3523, "졸업작품 발표회 안내", "dept-aicon", "2026-11-04", department="소프트웨어학부")
    put(table, "aicon", 3519, "졸업작품 발표회 안내", "dept-aicon", "2026-11-03", department="인공지능융합대학")
    put(table, "aicon", 3400, "졸업작품 발표회 안내", "dept-aicon", "2026-09-01", department="인공지능융합대학")
    put(table, "aicon", 3518, "[REDACTED_NAME] 교수 특강", "dept-aicon", "2026-11-03", department="정보융합학부")
    put(table, "aicon", 3517, "[REDACTED_NAME] 교수 특강", "dept-aicon", "2026-11-03", department="")
    put(table, "dept-biz", 2551, "취업박람회", "dept-biz", "2026-11-04", department="경영대학")
    rows = public_data.latest(table, "정보융합학부", 10)
    # the college-wide copy of the same week gives way to the department's; an older one is another notice,
    # and masked titles never count as the same
    assert ids(rows) == ["aicon-3524", "aicon-3518", "aicon-3517", "aicon-3400"]
    assert ids(public_data.search(table, "발표회", "정보융합학부")) == ["aicon-3524", "aicon-3400"]
    assert ids(public_data.latest(table, "국제통상학부", 10)) == ["dept-biz-2551"]  # 경영대학's posts are college-wide
    assert len(public_data.latest(table, "인공지능융합대학", 10)) == 6  # the college itself: every copy


def test_two_departments_without_boards_keep_only_their_rows(table):
    """"정보융합학부 로봇학부": both departments' rows and the college-wide ones, never the whole college board
    (other schools' posts) as when only a single department was filtered."""
    for no, school in ((3524, "정보융합학부"), (3526, "로봇학부"), (3523, "소프트웨어학부"), (3522, "컴퓨터정보공학부")):
        put(table, "aicon", no, "졸업작품 발표회 안내", "dept-aicon", "2026-11-04", department=school)
    put(table, "aicon", 3519, "졸업작품 발표회 안내", "dept-aicon", "2026-11-03", department="인공지능융합대학")
    put(table, "aicon", 3510, "학생회 선거 안내", "dept-aicon", "2026-11-02", department="인공지능융합대학")
    put(table, "aicon", 3509, "소프트웨어학부 캡스톤 안내", "dept-aicon", "2026-11-02", department="소프트웨어학부")
    rows = public_data.latest(table, "정보융합학부 로봇학부", 10)
    assert ids(rows) == ["aicon-3526", "aicon-3524", "aicon-3510"]  # each department's copy, not the college-wide one
    assert {r["department"] for r in rows} == {"정보융합학부", "로봇학부", "인공지능융합대학"}
    assert ids(public_data.search(table, "캡스톤", "정보융합학부 로봇학부")) == []


def facts(**extra):
    base = {"deadlines": [{"kind": "신청마감", "at": "2026-11-18T23:59:59+09:00", "text": "11.18.(수) 24:00까지"}],
            "target": "재학생", "eligibility": ["직전학기 12학점 이상"], "how_to_apply": "KLAS > 장학 > 장학금신청",
            "amount": "200만원", "contact_office": "학생복지팀 (02-940-5114)", "category_hint": "장학",
            "summary": "재학생 대상 2학기 장학생 선발", "sources_used": ["body"], "confidence": Decimal("0.9")}
    return {**base, **extra}


def test_search_finds_the_read_facts_after_the_titles(table):
    put(table, "kw-notice", 1, "2026학년도 2학기 교내장학 안내", "registration-scholarship", "2026-11-05",
        extracted=facts())
    put(table, "kw-notice", 2, "프론티어장학금 신청 안내", "registration-scholarship", "2026-11-01")  # never read
    put(table, "kw-notice", 3, "성적우수 장학 안내", "registration-scholarship", "2026-11-06",
        extracted=facts(summary="프론티어장학금과 함께 받을 수 없음", eligibility=["직전학기 15학점 이상"]))
    assert ids(public_data.search(table, "12학점")) == ["1"]  # only in the eligibility
    assert ids(public_data.search(table, "장학 klas 200만원")) == ["3", "1"]  # every word, across title and facts
    assert ids(public_data.search(table, "장학 없는말")) == []
    # a title match comes first, then a newer notice that has the word only in its facts
    assert ids(public_data.search(table, "프론티어장학금")) == ["2", "3"]
    assert ids(public_data.search(table, "")) == ["3", "1", "2"]  # no words: newest first, as before


def test_search_never_reaches_what_the_facts_mask(table):
    # stored before the current masking rules: the name is masked on the way out, so never found
    put(table, "kw-notice", 1, "근로장학생 모집", "registration-scholarship",
        extracted=facts(how_to_apply="홍길동 조교에게 이메일 hong@kw.ac.kr로 제출"))
    row = public_data.get(table, "1")
    assert "홍길동" not in row["extracted"]["how_to_apply"] and "hong@" not in row["extracted"]["how_to_apply"]
    assert public_data.search(table, "홍길동") == [] and public_data.search(table, "hong@kw.ac.kr") == []
    assert public_data.search(table, "5114") == []  # the contact line is not searched
    assert ids(public_data.search(table, "조교에게 제출")) == ["1"]  # what is shown is searched


def test_only_sure_fully_read_facts_are_served_and_only_a_deadline_is_called_one(table, monkeypatch):
    monkeypatch.setattr(public_data, "_today", lambda: date(2026, 11, 5))
    event = [{"kind": "행사", "at": "2026-11-12", "text": "설명회"}]
    put(table, "kw-notice", 1, "장학생 선발", "registration-scholarship", extracted=facts())
    put(table, "kw-notice", 2, "장학 설명회", "registration-scholarship", extracted=facts(deadlines=event))
    put(table, "kw-notice", 3, "근로장학 안내", "registration-scholarship", extracted=facts(confidence=Decimal("0.6")))
    put(table, "kw-notice", 4, "교외장학 안내", "registration-scholarship", extracted=facts(),
        read={"status": "partial", "body": "ok", "images": {"found": 2, "read": 1}, "files": {"found": 0, "read": 0}})
    # the text read in full, a poster skipped for good (too big): the facts are served, with the gap
    put(table, "kw-notice", 5, "국가장학 안내", "registration-scholarship", extracted=facts(),
        read={"status": "complete", "body": "ok", "images": {"found": 2, "read": 1}, "files": {"found": 0, "read": 0}})
    put(table, "kw-notice", 6, "학과장학 안내", "registration-scholarship", extracted=facts(),
        read={"status": "privacy_skip", "body": "ok", "images": {"found": 1, "read": 0}, "files": {"found": 0, "read": 0}})
    for n, status in ((7, "failed"), (8, "title_only")):
        put(table, "kw-notice", n, f"장학 안내 {n}", "registration-scholarship", extracted=facts(),
            read={"status": status, "body": "ok", "images": {"found": 0, "read": 0}, "files": {"found": 0, "read": 0}})
    put(table, "kw-notice", 9, "장학 안내 9", "registration-scholarship", extracted=facts(),  # a retry planned
        read={"status": "partial", "body": "ok", "retry_at": 4_000_000_000, "images": {"found": 1, "read": 0},
              "files": {"found": 0, "read": 0}})
    rows = {r["post_id"]: r for r in public_data.latest(table, limit=10)}
    assert rows["1"]["deadline"]["at"] == "2026-11-18T23:59:59+09:00" and rows["1"]["deadline_kind"] == "신청마감"
    # an event is no 마감: no "deadline", its date stays in the facts with its kind
    assert rows["2"]["deadline"] is None and rows["2"]["deadline_kind"] is None
    assert rows["2"]["extracted"]["deadlines"] == event
    for full in ("5", "6"):
        assert rows[full]["extracted"]["target"] == "재학생" and rows[full]["deadline_kind"] == "신청마감"
    assert rows["6"]["read"] == {"status": "privacy_skip", "missing": ["images"]}
    for unsure in ("3", "4", "7", "8", "9"):  # title, link and dates only
        assert not {"extracted", "deadline", "deadline_kind"} & set(rows[unsure])
        assert rows[unsure]["title"] and rows[unsure]["url"] and rows[unsure]["posted_date"] == TODAY
    assert rows["4"]["read"] == {"status": "partial", "missing": ["images"]}
    assert ids(public_data.latest(table, open_only=True)) == ["6", "5", "1"]
    assert ids(public_data.search(table, "12학점")) == ["6", "5", "2", "1"]  # unsure facts aren't searched either


# The nine titles and 21 student queries of the search audit: 13 found nothing when every word had to be in a title.
STUDENT_TITLES = {
    1: "수강포기 신청 안내", 2: "동계 계절학기 수강신청 안내", 3: "운해장학재단 장학생 선발 안내",
    4: "국가장학금 2차 신청 안내", 5: "국가근로장학생 모집", 6: "수강신청 정정 안내", 7: "취득학점포기",
    8: "다전공(복수전공, 부전공) 신청", 9: "일반휴학 및 복학 신청",
}
STUDENT_QUERIES = {  # query: the title it is about
    "드랍": 1, "드랍 언제까지": 1, "수강 포기 기간": 1, "계절학기 신청 기간": 2, "운해 장학금": 3, "운해장학 작년": 3,
    "국장": 4, "근장": 5, "수강정정": 6, "정정 기간": 6, "복전": 8, "휴학신청": 9, "휴학 신청 언제": 9,
    "수강포기": 1, "계절 신청": 2, "운해 장학": 3, "국가장학금 2차": 4, "국가근로": 5, "학점포기": 7,
    "복수전공 신청": 8, "휴학": 9,
}


@pytest.fixture
def student_titles(table):
    for i, title in STUDENT_TITLES.items():
        put(table, "kw-notice", i, title, "academic", posted=f"2026-10-{10 + i:02d}")
    return table


@pytest.mark.parametrize("query", STUDENT_QUERIES)
def test_student_phrasing_finds_the_notice_first(student_titles, query):
    info = public_data.search_info(student_titles, query, relax=True)
    assert ids(info["notices"])[:1] == [str(STUDENT_QUERIES[query])], info


def test_the_audit_zeros_are_relaxed_and_say_how(student_titles):
    info = public_data.search_info(student_titles, "드랍 언제까지", relax=True)
    assert info["relaxed"] and info["query_used"] == ["드랍(수강포기/수강철회)"] and info["dropped"] == ["언제까지"]
    assert info["topic"] == "수강포기"
    assert public_data.search_info(student_titles, "운해장학 작년", relax=True)["last_year"]
    exact = public_data.search_info(student_titles, "국가장학금 2차", relax=True)
    assert ids(exact["notices"]) == ["4"] and exact == {"notices": exact["notices"], "relaxed": False,
                                                        "query_used": ["국가장학금(국가장학)", "2차"], "dropped": [],
                                                        "last_year": False, "topic": "국가장학"}


def test_exact_matches_always_come_first(table):
    put(table, "kw-notice", 1, "수강정정 기간 안내", "academic", posted="2026-10-01")  # exact, older
    put(table, "kw-notice", 2, "2학기 수강신청 정정 안내", "academic", posted="2026-11-01")  # only via the synonym
    info = public_data.search_info(table, "수강정정", relax=True)
    assert ids(info["notices"]) == ["1", "2"] and info["relaxed"]
    assert [r.get("match") for r in info["notices"]] == [None, "relaxed"]  # a caller that re-sorts can tell
    assert ids(public_data.search(table, "수강정정")) == ["1"]  # internal callers: exact only, as before
    for i in range(3, 6):
        put(table, "kw-notice", i, f"수강정정 {i}차 안내", "academic", posted="2026-09-01")
    public_data.clear_cache()
    enough = public_data.search_info(table, "수강정정", relax=True)  # three or more exact hits: nothing else is added
    assert ids(enough["notices"]) == ["1", "5", "4", "3"] and not enough["relaxed"]


def test_relaxed_search_still_needs_every_word_of_a_short_query(table):
    put(table, "kw-notice", 1, "운해장학재단 장학생 선발 안내", "registration-scholarship")
    put(table, "kw-notice", 2, "교내 장학금 안내", "registration-scholarship")
    assert ids(public_data.search(table, "운해 장학금", relax=True)) == ["1"]
    assert public_data.search(table, "해동 장학금", relax=True) == []  # not every 장학 notice for a name we lack
    zero = public_data.search_info(table, "운해장학재단 2019", relax=True)
    assert zero["notices"] == [] and not zero["relaxed"] and zero["query_used"] == ["운해장학재단", "2019"]


def test_longer_queries_rank_by_words_matched(table):
    put(table, "kw-notice", 1, "전자공학과 졸업작품 전시회", "academic", posted="2026-11-03")
    put(table, "kw-notice", 3, "졸업작품 전시회 안내", "academic", posted="2026-11-04")  # one word of three
    put(table, "kw-notice", 2, "전자공학과 졸업작품 심사 일정", "academic", posted="2026-10-01")
    rows = public_data.search(table, "전자공 졸작 심사", relax=True)
    assert ids(rows) == ["2", "1"]  # all three words, then two of three; one of three is too few


def test_department_abbreviations_and_board_names(table):
    put(table, "aicon", 1, "졸업논문 제출 안내", "dept-aicon", department="컴퓨터정보공학부")
    put(table, "dept-ee", 2, "장학생 선발 안내", "dept-ee", department="")
    assert ids(public_data.search(table, "컴정공 졸논", relax=True)) == ["aicon-1"]
    assert ids(public_data.search(table, "전자공 장학", relax=True)) == ["dept-ee-2"]  # the board's own name counts


def test_until_and_year_bound_the_posted_date(table):
    put(table, "kw-notice", 1, "국가장학금 2차 신청 안내", "registration-scholarship", posted="2026-08-20")
    put(table, "kw-notice", 2, "국가장학금 2차 신청 안내(2025)", "registration-scholarship", posted="2025-08-21")
    put(table, "kw-notice", 3, "국가장학금 2차 신청 안내(2024)", "registration-scholarship", posted="2024-08-22")
    assert ids(public_data.search(table, "국가장학금 2차", relax=True)) == ["1", "2", "3"]
    assert ids(public_data.search(table, "국가장학금 2차", year=2025, relax=True)) == ["2"]
    assert ids(public_data.search(table, "국가장학금 2차", until=date(2025, 12, 31), relax=True)) == ["2", "3"]
    assert ids(public_data.search(table, "국장", year=2024, relax=True)) == ["3"]
    assert ids(public_data.latest(table, None, 10, year=2025)) == ["2"]
    assert ids(public_data.search(table, "국가장학금", since=date(2025, 6, 1), year=2025, relax=True)) == ["2"]


def test_departments_without_a_collected_board_are_not_unknown(table):
    for name in ("수학과", "환경공학과", "지능형로봇학과", "자연과학대학"):
        with pytest.raises(public_data.NotCollected) as caught:
            public_data.search(table, "장학", name, relax=True)
        assert "수집하지 않아요" in caught.value.message
    with pytest.raises(public_data.NotCollected) as college:
        public_data.latest(table, "공과대학")
    as_dict = college.value.as_dict()
    assert as_dict["error"] == "unknown_category" and as_dict["reason"] == "not_collected"  # old kw-mcp still reads it
    assert as_dict["boards"] == ["건축공학과", "화학공학과", "건축학과"]
    assert "건축공학과" in as_dict["message"]
    with pytest.raises(public_data.UnknownCategory) as other:
        public_data.search(table, "x", "없는분류", relax=True)
    assert not isinstance(other.value, public_data.NotCollected)
    assert public_data.resolve_category("정보융합학부") == {"dept-aicon"}  # a department with a college board is fine


def test_relaxed_search_scans_a_large_archive_quickly(table, monkeypatch):
    rows = [{"post_id": str(i), "title": f"{i}번 학과 행사 안내", "department": "교육지원팀", "category": "학사",
             "category_id": "academic", "posted_date": "2025-01-01", "pinned": False, "url": "u",
             "_source": "kw-notice"} for i in range(20000)]
    rows[12345]["title"] = "수강신청 정정 안내"
    monkeypatch.setattr(public_data, "notices", lambda *a, **k: rows)
    started = time.perf_counter()
    assert ids(public_data.search(table, "수강정정 언제", relax=True)) == ["12345"]
    assert time.perf_counter() - started < 1.0


def test_alternatives_are_kept_narrow():
    from kwcampus.search_terms import plan

    assert plan("성적 이의신청").used() == ["성적", "이의신청"]  # 성적 is its own word, not 이의신청's synonym too
    assert plan("마이크로").used() == ["마이크로(마이크로전공)"]  # not 마이크 + 로
    assert "공결" not in plan("예비군").used()[0] and "등록" not in plan("등록금").groups[0].alternatives
    assert plan("장학금이 언제").groups[0].alternatives[:2] == ("장학금이", "장학금")
    general = plan("학사 일정 언제")  # 학사 alone would match the whole 학사 board
    assert general.used() == ["학사", "일정"] and general.dropped == ("언제",)
    assert plan("휴학 기간 언제").used() == ["휴학"]


def test_a_generic_word_with_a_title_word_needs_both(table):
    put(table, "kw-notice", 1, "2026학년도 학사 일정 안내", "academic", posted="2026-10-01")
    put(table, "kw-notice", 2, "도서관 휴관 안내", "academic")
    assert ids(public_data.search(table, "학사 일정 언제", relax=True)) == ["1"]
