"""How a notice looks in Discord: the embed the sender (discord.py) posts and re-renders on each edit.

render(item, mentions, now, edited_on, closed) is the whole message body: the role mentions as its text (embeds
never ping) and one embed: the title linking to the notice, a color by topic (COLORS; red for 긴급), 대상 and 신청
from what extract.py read on its page when that is there and sure enough (shown_facts), fields for 부서, 게시일,
수정일 and 마감, the board's label in the footer, and 총학생회's poster as a thumbnail when the notice row carries
its Supabase address (never an image on a school server: Discord would fetch it there on every view, outside
our per-server caps). A title the school changed turns it amber with "수정됨 11/6" (EDITED_COLOR), a passed
신청마감 grey with "마감됨" (CLOSED_COLOR). A title that may carry a person's name (risky) goes out as SAFE_TITLE
with the link, 분류 and 게시일 only. Everything stays within Discord's embed limits (EMBED_*).

No Discord call, no AWS: the dispatcher (its fill-in check, shown_facts), the sender and scripts/discord_demo.py
share it.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

from kwcampus.config import KST
from kwcampus.extract import (
    MIN_CONFIDENCE,
    agreed,
    deadline_of,
    next_application,
    parse_at,
    sure,
)
from kwcampus.notice_assets import thumbnail_ok
from kwcampus.routing import (
    CATEGORY_LABEL,
    TOPIC_BY_KEY,
    URGENT,
    is_urgent,
    name_risk,
    topic_for,
    urgent_source,
)

# Discord's embed limits (characters); all text of one embed together at most EMBED_TOTAL.
EMBED_TITLE, EMBED_DESCRIPTION, EMBED_FIELD, EMBED_FOOTER, EMBED_TOTAL = 256, 4096, 1024, 2048, 6000
# Embed colors by subscription topic (topics.TOPICS): one per channel topic, one shared by every college,
# red for 긴급 (the notices that ring the 긴급 role). A topic-less category (총동문회) gets 일반's.
COLORS = {
    "academic": 0x3B82F6,  # 학사 blue
    "scholarship": 0x22C55E,  # 장학 green
    "career": 0x8B5CF6,  # 취업 purple
    "international": 0x14B8A6,  # 국제 teal
    "general": 0x64748B,  # 일반 grey-blue
    "college": 0xEC4899,  # 단과대·학과 pink
    URGENT: 0xEF4444,  # 긴급 red
}
EDITED_COLOR = 0xF59E0B  # amber: the school changed the title
CLOSED_COLOR = 0x9CA3AF  # grey: the application deadline has passed
SOURCE_LABEL = "광운대 공지"
# A message is filled in with the facts read after it went out (changed ["extracted"]) only this long.
FILL_WINDOW = timedelta(days=14)
SUMMARY_MIN_CONFIDENCE = MIN_CONFIDENCE  # the floor reminders, the 마감됨 close and readers share
SAFE_TITLE = "새 글이 올라왔어요. 제목은 링크를 눌러 확인해 주세요."
_WEEKDAYS = "월화수목금토일"
_MARKDOWN = re.compile(r"([\\*_~`|>\[\]()#])")


def escape(text: str) -> str:
    return _MARKDOWN.sub(r"\\\1", text)


def risky(item: dict) -> bool:
    """The title may carry a person's name (routing.name_risk): shown as SAFE_TITLE, nobody pinged."""
    return name_risk(str(item.get("category_id", "")), str(item.get("title") or ""))


def when_label(at: str) -> str:
    """"11/18(수) 24:00" (a deadline at the day's end is stored as 23:59:59), or "11/18(수)"."""
    day, timed = parse_at(at)
    when = f"{day.month}/{day.day}({_WEEKDAYS[day.weekday()]})"
    if timed:
        clock = datetime.fromisoformat(at).astimezone(KST)
        when += " 24:00" if (clock.hour, clock.minute, clock.second) == (23, 59, 59) else f" {clock:%H:%M}"
    return when


# Kinds a student must act by: the only ones the embed calls 마감 (a 행사 or 기타 date is an 일정).
DEADLINE_KINDS = frozenset({"신청마감", "서류마감"})


def shown_facts(item: dict, today: date) -> dict | None:
    """What a message shows of the notice's extracted facts: {"target", "how", "deadline", "kind"} (deadline: the
    `at` of the 신청마감, else any deadline, still ahead; kind: its kind, so only a 신청마감 or 서류마감 is
    labelled 마감 and anything else 일정), with empty parts left empty. None without facts,
    when the model was unsure (extract.sure), for a title that may name someone, or when nothing is left to
    show. A deadline kind two reads dated differently (`conflict`) is never shown."""
    facts = item.get("extracted")
    if not isinstance(facts, dict) or risky(item) or not sure(facts):
        return None
    facts = agreed(facts)
    deadline = next_application(facts, today) or deadline_of(facts, today)
    if deadline and parse_at(deadline["at"])[0] < today:
        deadline = None
    target, how = (" ".join(str(facts.get(k) or "").split()) for k in ("target", "how_to_apply"))
    if not (target or how or deadline):
        return None
    return {"target": target, "how": how, "deadline": str(deadline["at"]) if deadline else "",
            "kind": str(deadline.get("kind") or "") if deadline else ""}


def _cut(text: str, limit: int) -> str:
    """At most `limit` characters, "…" at the end when cut; no lone escaping backslash left before it."""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip("\\") + "…"


def _color(item: dict) -> int:
    category = str(item.get("category_id", ""))
    if not risky(item) and urgent_source(category) and is_urgent(str(item.get("title") or "")):
        return COLORS[URGENT]
    topic = topic_for(category) or "general"
    return COLORS["college"] if topic in TOPIC_BY_KEY and TOPIC_BY_KEY[topic].college else COLORS.get(topic, COLORS["general"])


def _day_label(day: str) -> str:
    """"2026-11-06" -> "11/6"."""
    d = date.fromisoformat(day)
    return f"{d.month}/{d.day}"


def embed(item: dict, now: datetime, edited_on: str | None = None, closed: bool = False) -> dict:
    """The notice as a Discord embed. edited_on: the day the school changed its title (amber); closed: its
    application deadline has passed (grey). Titles don't render markdown, description and fields do."""
    hidden = risky(item)  # a title that may name someone
    label = CATEGORY_LABEL.get(str(item.get("category_id")), "공지")
    posted, updated = str(item.get("posted_date") or ""), str(item.get("updated_date") or "")
    facts = shown_facts(item, now.astimezone(KST).date())
    fields = []
    if (department := escape(str(item.get("department") or "").strip())) and not hidden:
        fields.append(("부서", department))
    if posted:
        fields.append(("게시일", posted))
    if updated and posted and updated != posted and not hidden:
        fields.append(("수정일", updated))
    if facts and facts["deadline"]:
        fields.append(("마감" if facts["kind"] in DEADLINE_KINDS else "일정", when_label(facts["deadline"])))
    footer = f"{label} · {SOURCE_LABEL}"
    if edited_on:
        footer += f" · 수정됨 {_day_label(edited_on)}"
    if closed:
        footer += " · 마감됨"
    out: dict = {
        "title": _cut(SAFE_TITLE if hidden else " ".join(str(item["title"]).split()), EMBED_TITLE),
        "url": str(item["url"]),
        "color": CLOSED_COLOR if closed else EDITED_COLOR if edited_on else _color(item),
    }
    lines = [f"{name}: {escape(facts[key])}" for name, key in (("대상", "target"), ("신청", "how"))
             if facts and facts[key]]
    used = len(out["title"]) + len(footer) + sum(len(n) + len(v) for n, v in fields)
    if lines:  # the only part that could grow long: it gives way to the rest within the total
        out["description"] = _cut("\n".join(lines), max(1, min(EMBED_DESCRIPTION, EMBED_TOTAL - used)))
    if fields:
        out["fields"] = [{"name": n, "value": _cut(v, EMBED_FIELD), "inline": True} for n, v in fields]
    out["footer"] = {"text": _cut(footer, EMBED_FOOTER)}
    # Only 총학생회's posters on its Supabase storage, never a school server's image: Discord would fetch
    # that from the school on every view, outside our per-server caps. None for a title that may name someone.
    thumb = str(item.get("thumb") or "")
    if thumb and not hidden and thumbnail_ok(thumb):
        out["thumbnail"] = {"url": thumb}
    return out


def render(item: dict, mentions: list[str] | None = None, now: datetime | None = None,
           edited_on: str | None = None, closed: bool = False) -> dict:
    """The message: its text is the role mentions alone (embeds never ping), the notice is the embed. The
    link sits in the embed's title only, so Discord adds no preview of its own."""
    return {"content": " ".join(f"<@&{m}>" for m in mentions or []),
            "embeds": [embed(item, now or datetime.now(UTC), edited_on, closed)]}
