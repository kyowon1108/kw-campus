"""Post sample notice embeds to the private #운영 channel, so the operator sees every look a notice can take.

    uv run python scripts/discord_demo.py           # print the messages only
    uv run python scripts/discord_demo.py --apply   # post them to #운영

The samples are made up ("[예시]" titles) and are rendered by embeds.render, the same code the sender uses.
They go to the "ops" channel of /kw/discord/channels only, ping nobody (allowed_mentions parse []; a role
mention shows as text), and nothing is written to kw-delivery. The bot token is read from SSM and never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime, timedelta

import boto3
from boto3.dynamodb.conditions import Key

from kwcampus import discordapi, embeds, smallboards, store
from kwcampus.config import (
    DISCORD_CHANNELS_PARAM,
    DISCORD_ROLES_PARAM,
    DISCORD_TOKEN_PARAM,
    KST,
    PUBLIC_TABLE,
)
from kwcampus.notice_assets import thumbnail_ok

NOTICE_URL = "https://www.kw.ac.kr/ko/life/notice.jsp"


def _facts(target: str, how: str, deadline: datetime) -> dict:
    return {"confidence": 0.9, "target": target, "how_to_apply": how,
            "deadlines": [{"kind": "신청마감", "at": deadline.replace(hour=23, minute=59, second=59).isoformat()}]}


def council_poster() -> str:
    """A real 총학생회 poster address stored with its notice (smallboards keeps it for new posts), or ""."""
    table = boto3.resource("dynamodb").Table(PUBLIC_TABLE)
    page = table.query(KeyConditionExpression=Key("PK").eq(store.source_pk(smallboards.COUNCIL.source)),
                       ProjectionExpression="thumb", ScanIndexForward=False)
    return next((str(i["thumb"]) for i in page["Items"] if thumbnail_ok(str(i.get("thumb") or ""))), "")


def samples(now: datetime, poster: str = "") -> list[tuple[str, dict, dict]]:
    """(caption, item, render options) for each look."""
    today = now.astimezone(KST)
    day = today.date().isoformat()
    soon = today + timedelta(days=6)
    base = {"url": NOTICE_URL, "posted_date": day, "updated_date": day}
    looks = [
        ("1. 학사 공지 (본문을 읽어 대상·신청·마감이 채워진 모습)",
         {**base, "title": "[예시] 2027학년도 1학기 수강신청 안내", "category_id": "academic", "department": "교육지원팀",
          "extracted": _facts("재학생 전체", "KLAS 수강신청 메뉴", soon)}, {"topic": "academic"}),
        ("2. 장학 공지 (올린 직후, 아직 본문을 읽기 전)",
         {**base, "title": "[예시] 2학기 교내장학금 신청 안내", "category_id": "registration-scholarship",
          "department": "학생복지팀"}, {"topic": "scholarship"}),
        ("3. 취업 공지", {**base, "title": "[예시] 기업 채용설명회 안내", "category_id": "job", "department": "경력개발팀",
                       "extracted": _facts("4학년 및 졸업예정자", "경력개발팀 홈페이지 사전 신청", soon)}, {"topic": "career"}),
        ("4. 국제 공지", {**base, "title": "[예시] 2027-1 교환학생 모집", "category_id": "international-exchange",
                       "department": "국제교류팀"}, {"topic": "international"}),
        ("5. 학과 공지 (단과대 역할)", {**base, "title": "[예시] 졸업작품 전시회 안내", "category_id": "dept-ee",
                                "department": "전자공학과"}, {"topic": "ei"}),
        ("6. 긴급 공지 (학교 전체, 휴강·통제)", {**base, "title": "[예시] 폭설로 인한 휴강 안내", "category_id": "general",
                                     "department": "교육지원팀"}, {"topic": "general", "urgent": True}),
        ("7. 학교가 제목을 고친 공지 (주황)", {**base, "title": "[예시] 기숙사 입사 일정 변경 안내(수정)", "category_id": "student",
                                   "department": "학생지원팀", "updated_date": (today + timedelta(days=1)).date().isoformat()},
         {"topic": "general", "edited_on": day}),
        ("8. 마감이 지난 공지 (회색)", {**base, "title": "[예시] 해외 봉사단 모집", "category_id": "volunteer",
                                "department": "사회봉사센터"}, {"topic": "general", "closed": True}),
        ("9. 총학생회 공지 (포스터 썸네일)", {**base, "title": "[예시] 동계 귀향버스 신청", "category_id": "office-council",
                                    "department": "총학생회", "thumb": poster}, {"topic": "general"}),
        ("10. 이름이 들어갈 수 있는 제목 (제목 숨김, 멘션 없음)", {**base, "title": "[예시] 2026 학술제 수상자 명단",
                                                 "category_id": "dept-ee", "department": "전자공학과"}, {}),
    ]
    return [x for x in looks if poster or not x[0].startswith("9.")]  # no stored poster yet: skip that look


def messages(now: datetime, roles: dict[str, str], poster: str = "") -> list[dict]:
    out = [{"content": "🧪 디스코드 공지 모양 예시예요. 실제 공지가 아니고, 아무도 멘션하지 않아요.", "allowed_mentions": {"parse": []}}]
    for caption, item, opts in samples(now, poster):
        mentions = [roles[k] for k in (opts.get("topic"), "urgent" if opts.get("urgent") else None) if k and roles.get(k)]
        rendered = embeds.render(item, mentions, now, opts.get("edited_on"), bool(opts.get("closed")))
        content = "\n".join(x for x in (caption, rendered["content"]) if x)
        out.append({"content": content, "embeds": rendered["embeds"], "allowed_mentions": {"parse": []}})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="post to #운영 (default: print only)")
    args = parser.parse_args()
    ssm = boto3.client("ssm")
    roles = (json.loads(ssm.get_parameter(Name=DISCORD_ROLES_PARAM)["Parameter"]["Value"]).get("roles") or {})
    channel = json.loads(ssm.get_parameter(Name=DISCORD_CHANNELS_PARAM)["Parameter"]["Value"]).get("ops")
    if not discordapi.is_snowflake(channel):
        print("no #운영 channel in", DISCORD_CHANNELS_PARAM, file=sys.stderr)
        return 1
    batch = messages(datetime.now(UTC), {k: str(v) for k, v in roles.items()}, council_poster())
    if not args.apply:
        print(json.dumps(batch, ensure_ascii=False, indent=1))
        print(f"\n{len(batch)} messages; --apply posts them to #운영", file=sys.stderr)
        return 0
    token = discordapi.clean_token(ssm.get_parameter(Name=DISCORD_TOKEN_PARAM, WithDecryption=True)["Parameter"]["Value"])
    if problem := discordapi.token_problem(token):
        print(problem, file=sys.stderr)
        return 1
    for body in batch:
        discordapi.call("POST", f"/channels/{channel}/messages", token, body)
        time.sleep(1.5)  # well under the channel's rate limit
    print(f"posted {len(batch)} messages to #운영")
    return 0


if __name__ == "__main__":
    sys.exit(main())
