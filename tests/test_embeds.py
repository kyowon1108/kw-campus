"""How a notice looks in Discord (embeds.py): one embed, colors by topic, the facts read from its page, and
Discord's limits. The sender's use of it (posting, editing, mentions) is in test_delivery.py."""

import json

from test_delivery import DAY, DEPT, FACTS, NOTICE

from kwcampus import embeds

COUNCIL_THUMB = ("https://lqptfesfsgpdjlzwxhbt.supabase.co/storage/v1/object/public/uploads/images/"
                 "0f8fad5b-d9cb-469f-a165-70867728950e.png")


def test_render_is_one_embed_and_the_text_only_mentions():
    body = embeds.render({**NOTICE, "title": "**긴급** @everyone [링크](x)", "department": "정보*운영*팀"})
    assert body["content"] == ""  # no mentions: nothing but the embed
    (embed,) = body["embeds"]
    assert embed["title"] == "**긴급** @everyone [링크](x)"  # embed titles show markdown as typed; embeds never ping
    assert embed["url"] == NOTICE["url"] and NOTICE["url"] not in json.dumps({**embed, "url": ""})
    assert embed["fields"][0] == {"name": "부서", "value": "정보\\*운영\\*팀", "inline": True}  # fields render markdown
    assert embeds.render(NOTICE, ["777", "779"])["content"] == "<@&777> <@&779>"


def test_render_shows_the_sites_updated_date():
    fields = lambda item: [(f["name"], f["value"]) for f in embeds.render(item)["embeds"][0]["fields"]]
    assert fields({**NOTICE, "updated_date": "2026-10-20"}) == [
        ("부서", "정보운영팀"), ("게시일", "2026-10-15"), ("수정일", "2026-10-20")]
    assert fields({**NOTICE, "updated_date": "2026-10-15"}) == [("부서", "정보운영팀"), ("게시일", "2026-10-15")]


def test_a_normal_notice_is_one_embed_colored_by_topic():
    item = {**NOTICE, "category_id": "registration-scholarship", "title": "2학기 장학생 선발 안내",
            "updated_date": "2026-10-16", "extracted": FACTS}
    body = embeds.render(item, ["778"], DAY)
    assert body == {"content": "<@&778>", "embeds": [{
        "title": "2학기 장학생 선발 안내", "url": NOTICE["url"], "color": embeds.COLORS["scholarship"],
        "description": "대상: 재학생\\(소득 0\\~9구간\\)\n신청: KLAS 장학조회",
        "fields": [{"name": "부서", "value": "정보운영팀", "inline": True},
                   {"name": "게시일", "value": "2026-10-15", "inline": True},
                   {"name": "수정일", "value": "2026-10-16", "inline": True},
                   {"name": "마감", "value": "11/18(수) 24:00", "inline": True}],
        "footer": {"text": "등록/장학 · 광운대 공지"}}]}
    colors = {c: embeds.render({**NOTICE, "category_id": c})["embeds"][0]["color"]
              for c in ("academic", "external", "international-student", "general", "dept-ee", "office-alumni")}
    assert colors == {"academic": 0x3B82F6, "external": 0x8B5CF6, "international-student": 0x14B8A6,
                      "general": 0x64748B, "dept-ee": 0xEC4899, "office-alumni": 0x64748B}


def test_urgent_notices_are_red_but_a_departments_cancelled_class_keeps_its_college_color():
    assert embeds.render({**NOTICE, "title": "11/7(금) 화도관 출입 통제 안내"})["embeds"][0]["color"] == 0xEF4444
    assert embeds.render({**DEPT, "title": "전자회로 휴강 안내"})["embeds"][0]["color"] == embeds.COLORS["college"]


def test_a_title_that_may_name_someone_shows_only_category_and_date():
    item = {**DEPT, "title": "축하합니다! 홍길동 학생 OO경진대회 수상", "updated_date": "2026-03-05",
            "extracted": FACTS, "thumb": COUNCIL_THUMB}
    (embed,) = embeds.render(item, [], DAY)["embeds"]
    assert embed == {"title": embeds.SAFE_TITLE, "url": DEPT["url"], "color": embeds.COLORS["college"],
                     "fields": [{"name": "게시일", "value": "2026-03-02", "inline": True}],
                     "footer": {"text": "전자공학과 · 광운대 공지"}}


def test_only_the_councils_supabase_poster_becomes_a_thumbnail():
    council = {**NOTICE, "category_id": "office-council", "thumb": COUNCIL_THUMB}
    assert embeds.render(council)["embeds"][0]["thumbnail"] == {"url": COUNCIL_THUMB}
    for url in ("https://www.kw.ac.kr/upload/poster.png", "https://ee.kw.ac.kr/x.jpg",
                COUNCIL_THUMB.replace("https://", "http://"), COUNCIL_THUMB + "?w=1",
                "https://lqptfesfsgpdjlzwxhbt.supabase.co.evil.com/storage/v1/object/public/uploads/images/a.png"):
        assert "thumbnail" not in embeds.render({**council, "thumb": url})["embeds"][0], url


def test_embeds_stay_within_discords_limits():
    long = {**NOTICE, "title": "가" * 400, "department": "*" * 2000,
            "extracted": {**FACTS, "target": "나" * 3000, "how_to_apply": "다" * 3000}}
    (embed,) = embeds.render(long, [], DAY)["embeds"]
    assert len(embed["title"]) == 256 and embed["title"].endswith("…")
    assert all(len(f["value"]) <= 1024 for f in embed["fields"]) and not embed["fields"][0]["value"].endswith("\\…")
    assert len(embed["description"]) <= 4096
    total = (len(embed["title"]) + len(embed["description"]) + len(embed["footer"]["text"])
             + sum(len(f["name"]) + len(f["value"]) for f in embed["fields"]))
    assert total <= 6000


def test_only_an_application_deadline_is_called_마감():
    from datetime import UTC, datetime

    from kwcampus import embeds

    now = datetime(2026, 11, 10, 3, tzinfo=UTC)
    base = {"title": "취업박람회 안내", "url": "https://www.kw.ac.kr/x", "category_id": "general", "department": "경력개발팀",
            "posted_date": "2026-11-09", "updated_date": "2026-11-09"}
    event = {**base, "extracted": {"confidence": 0.9, "target": "재학생",
                                  "deadlines": [{"kind": "행사", "at": "2026-11-20T13:00:00+09:00"}]}}
    apply = {**base, "extracted": {"confidence": 0.9, "target": "재학생",
                                  "deadlines": [{"kind": "신청마감", "at": "2026-11-18T23:59:59+09:00"}]}}
    names = lambda item: [f["name"] for f in embeds.embed(item, now)["fields"]]
    assert "일정" in names(event) and "마감" not in names(event)
    assert "마감" in names(apply) and "일정" not in names(apply)
