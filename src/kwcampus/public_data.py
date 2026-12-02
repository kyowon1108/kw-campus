"""Read-side queries over kw-public for the public MCP tools and JSON API.

All items of one source live in one partition, so a single Query (a few hundred items
at most, thanks to the 120-day TTL) is enough; filtering happens in memory.

What goes out is masked once more on the way (redaction.redact_text), so a title stored before
the current redaction version never shows a name. Expired items (ttl passed, the DynamoDB sweep
can lag by days) and items taken down by hand are never served. The same notice cross-posted by
several boards (the very same title, brackets included) comes back once, with the other copies'
post ids in "also" and their boards in "also_boards", so a department filter still finds its copy.

A department without a board of its own (정보융합학부: its posts sit on the 인공지능융합대학 board with
the department set) is a category too: its college's board, only the rows of that department and
the college-wide ones (no department, or the college's own name). Of a notice posted both college-wide
and for the department, the department's copy comes back; other departments' copies never do.

A notice whose page text was read (extract.py) in full, with facts sure enough (extract.sure, the floor the
Discord embed uses), also carries "extracted" (deadlines, 대상, 자격, 신청 방법, 금액, 문의 부서, as a model
read them), "deadline" and "deadline_kind": only a 마감 (extract.DEADLINE_KINDS: 신청마감, 서류마감) is called
one, the earliest 신청마감 still ahead, else the earliest 마감 still ahead, else the earliest one; a notice with
only events or other dates has "deadline": null. Its "extracted" deadlines keep their kinds. One read only in
part also carries "read": {"status": partial | pending | failed | title_only | privacy_skip, "missing": [body,
images, files]}, so an assistant can send students to the original poster. A row whose text was read in full keeps
its facts even if some images or files were skipped (complete, body_only, privacy_skip); a partial, failed or
pending one, and one whose facts are unsure, has the title, link and dates only (no "extracted", no "deadline").
A date or amount only a poster gave carries "from_image": true (a deadline) or "amount_from_image": true. Rows without them keep their old shape.
open_only / deadline_after keep only notices whose deadline is today or later (KST) / on or after a day.
search also looks in those facts as served (masked), title and department matches first. When the words match
fewer than FEW rows as written, it also reads them the way students write them (search_terms: synonyms, words run
together, question words dropped) and adds those rows after the exact ones; search_info says how.
until / year bound the posted date (and bring in the archived rows, 2022-03 onward). A department or college whose
board is not collected (NOT_COLLECTED) is refused with NotCollected, not the generic UnknownCategory.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime

from boto3.dynamodb.conditions import Key
from kw_mcp.combined import COLLEGE_OF_DEPARTMENT

from kwcampus import (
    archive,
    deptboards,
    extract,
    search_terms,
    smallboards,
    wixfeeds,
    wwwboards,
)
from kwcampus.config import KST, NOTICE_SOURCE
from kwcampus.kwnotice.redaction import redact_text
from kwcampus.routing import CATEGORY_LABEL, QUIET_CATEGORIES

_CACHE: dict[str, tuple[float, list[dict], frozenset]] = {}
CACHE_S = 60
ARCHIVE_CACHE_S = 600  # the archive grows only at night, a page at a time
# Copies of one notice posted by several boards within this many days fold into one result.
CROSS_POST_DAYS = 7
MAX_LIMIT = 50  # rows one answer carries
# Fewer exact matches than this and search also reads the query the way students write it (search_terms).
FEW = 3
# The department boards' own cap (/api/notices with a 학과 category, the bridge's my_notices): the
# student's department is picked out of these afterwards, so 50 rows over 26 boards ran out too soon.
DEPARTMENT_LIMIT = 200
_NOT_WORD = re.compile(r"[\W_]+")

DEPARTMENT_IDS = frozenset(cid for cid in CATEGORY_LABEL if cid.startswith("dept-"))
# The department each department board's notices belong to: its label, but a department's second board
# (전기공학과 취업) belongs to the department, so "전기공학과" finds both and the bridge picks both.
DEPARTMENT_OF: dict[str, str] = {cid: CATEGORY_LABEL[cid] for cid in DEPARTMENT_IDS} | {
    b.category_id: b.department for b in deptboards.BOARDS if not b.office}
_SCHOLARSHIP = frozenset({"registration-scholarship"})
_JOB = frozenset({"job"})
# Common words people use for a category. "취업" is the 취업게시판's own label; "외부" still finds
# the main board's outside notices.
_ALIASES: dict[str, frozenset[str]] = {
    "장학": _SCHOLARSHIP, "장학금": _SCHOLARSHIP, "장학생": _SCHOLARSHIP, "등록": _SCHOLARSHIP,
    "등록금": _SCHOLARSHIP,
    "채용": _JOB, "취업관련": _JOB, "취업정보": _JOB, "일자리": _JOB, "인턴": _JOB,
    "대외활동": frozenset({"external"}),
    "국제": frozenset({"international-exchange", "international-student", "office-oia"}),  # + 국제처's own board
    "교환학생": frozenset({"international-exchange"}), "유학생": frozenset({"international-student", "office-oia"}),
    "대학원": frozenset({"office-grad"}),
    "학과": DEPARTMENT_IDS, "학과공지": DEPARTMENT_IDS, "단과대": DEPARTMENT_IDS, "학부": DEPARTMENT_IDS,
    "인융대": frozenset({"dept-aicon"}), "인공지능융합": frozenset({"dept-aicon"}),
    "전정대": frozenset({"dept-ei"}), "전자정보공대": frozenset({"dept-ei"}), "인사대": frozenset({"dept-chss"}),
    "경영대": frozenset({"dept-biz"}), "참빛": frozenset({"dept-kwlife"}), "인제니움": frozenset({"dept-ingenium"}),
    "미컴": frozenset({"dept-media"}),
    "동문회": frozenset({"office-alumni"}), "동문": frozenset({"office-alumni"}),
    "학생회": frozenset({"office-council"}), "실습": frozenset({"office-internship"}),
}
# Every collected board: the main notice board, department boards and feeds, the 취업게시판, the FAQ, and
# 총동문회, 총학생회 and 현장실습 (smallboards).
SOURCES = (NOTICE_SOURCE, "aicon", *(b.source for b in (*deptboards.BOARDS, *wixfeeds.FEEDS, *wwwboards.BOARDS,
                                                         *smallboards.BOARDS)))


class UnknownCategory(ValueError):
    """A category filter that matches nothing; never answered with every category instead."""

    def __init__(self, category: str):
        self.category = category
        self.valid = valid_labels()
        super().__init__(f'unknown_category: "{category}" is not a notice category. '
                         f"Use one of: {', '.join(self.valid)}")

    def as_dict(self) -> dict[str, object]:
        return {"error": "unknown_category", "category": self.category, "valid": self.valid}


# Departments and colleges students ask for whose boards are not collected (no board, or one we don't read):
# a category naming one gets NotCollected, not the long list of UnknownCategory.
NOT_COLLECTED = frozenset({
    "환경공학과", "수학과", "전자바이오물리학과", "국제학부", "정보콘텐츠학과", "자산관리학과", "지능형로봇학과",
    "공과대학", "자연과학대학", "정책법학대학", "산학협력단", "광운대신문"})


class NotCollected(UnknownCategory):
    """A department or college whose board is not collected. Caught wherever UnknownCategory is."""

    def __init__(self, category: str):
        name = "".join(category.split())
        self.category = category
        self.valid = valid_labels()
        # A college without a board of its own: the boards of its departments that are collected.
        self.boards = [d for d, college in COLLEGE_OF_DEPARTMENT.items()
                       if college == name and d in DEPARTMENT_OF.values()]
        self.message = f"{name} 게시판은 수집하지 않아요. 학과·단과대 홈페이지 공지를 직접 확인해 주세요."
        if self.boards:
            self.message += f" 이 단과대의 {', '.join(self.boards)} 게시판은 category로 찾을 수 있어요."
        ValueError.__init__(self, f"not_collected: {self.message}")

    def as_dict(self) -> dict[str, object]:
        # "error" stays unknown_category so a kw-mcp that predates "reason" still answers as before.
        return {**super().as_dict(), "reason": "not_collected", "message": self.message,
                **({"boards": self.boards} if self.boards else {})}


def valid_labels() -> list[str]:
    return list(dict.fromkeys(CATEGORY_LABEL.values()))


_LABEL_WORDS = re.compile(r"[\s/·]+")


def _college_board(department: str) -> frozenset[str]:
    """The college board to read for a department (spaces ignored) without a board of its own, by
    kw_mcp.combined.COLLEGE_OF_DEPARTMENT; empty when it has its own board, isn't a department we know,
    or its college's board isn't collected."""
    name = "".join(department.split())
    college = COLLEGE_OF_DEPARTMENT.get(name)
    if college is None or any(CATEGORY_LABEL[cid] == name for cid in DEPARTMENT_IDS):
        return frozenset()
    return frozenset(cid for cid in DEPARTMENT_IDS if CATEGORY_LABEL[cid] == college)


def departments_of(value: str | None) -> frozenset[str]:
    """The departments without a board of their own that a category value names (the whole value or its
    words): their college's board is then kept to their rows and the college-wide ones. Empty otherwise.
    resolve_category refuses departments of different colleges, so they always share one board."""
    if not value or not value.strip():
        return frozenset()
    return frozenset("".join(word.split()) for word in (value, *value.split()) if _college_board(word))


def _resolve_one(v: str) -> frozenset[str] | None:
    if v in CATEGORY_LABEL:
        return frozenset({v})
    by_label = frozenset(cid for cid, label in CATEGORY_LABEL.items() if v in (label, DEPARTMENT_OF.get(cid)))
    if by_label:
        return by_label
    if v.casefold() in _ALIASES or v in _ALIASES:
        return _ALIASES.get(v) or _ALIASES[v.casefold()]
    if college := _college_board(v):  # 정보융합학부: the 인공지능융합대학 board (filtered in _filter)
        return college
    if len(v) < 2:
        return None
    # The start of a label or of one of its words: "건축" is 건축공학과 and 건축학과, but "공지" is
    # not 인공지능융합대학 and "공과대학" is not 전자정보공과대학.
    part = frozenset(cid for cid, label in CATEGORY_LABEL.items()
                     if any(word.startswith(v) for word in _LABEL_WORDS.split(label)))
    if part:
        return part
    # A label a one-word value starts with ("학사공지" is 학사), when only one label fits. Several
    # words are judged word by word in resolve_category ("학생 장학금" is not 학생).
    if len(v.split()) > 1:
        return None
    within = frozenset(cid for cid, label in CATEGORY_LABEL.items() if len(label) >= 2 and v.startswith(label))
    return within if len(within) == 1 else None


def resolve_category(value: str | None) -> frozenset[str] | None:
    """Category ids for an id ("academic"), a label ("학사"), an alias ("장학금", "학과"), the start
    of labels or their words ("건축" -> 건축공학과 and 건축학과) or a label it starts with ("학사공지").
    Several words must agree ("전자공학과 공지" is 전자공학과; "학생 장학금" names two categories and
    is refused). None: no filter. UnknownCategory otherwise."""
    if not value or not value.strip():
        return None
    v = value.strip()
    found = _resolve_one(v)
    if found:
        return found
    words = v.split()
    if len(words) > 1:
        each = {ids for word in words if (ids := _resolve_one(word))}
        if len(each) == 1:
            return each.pop()
    if (name := "".join(v.split())) in NOT_COLLECTED or any(word in NOT_COLLECTED for word in words):
        raise NotCollected(name if name in NOT_COLLECTED else next(w for w in words if w in NOT_COLLECTED))
    raise UnknownCategory(v)


def _category_ids(category: str | Iterable[str] | None) -> frozenset[str] | None:
    """resolve_category for a value, or a set of category ids as it is (the bridge asks for the
    student's own boards by id)."""
    if category is None or isinstance(category, str):
        return resolve_category(category)
    return frozenset(category)


def only_departments(category: str | None) -> bool:
    """True when the category names department or college boards only (the generic 학과 too)."""
    ids = resolve_category(category)
    return bool(ids) and ids <= DEPARTMENT_IDS


def category_id(value: str | None) -> str | None:
    """One category id for a value that names exactly one category; None otherwise."""
    try:
        ids = resolve_category(value)
    except UnknownCategory:
        return None
    return next(iter(ids)) if ids and len(ids) == 1 else None


def _query_all(table, pk: str) -> list[dict]:
    items, kwargs = [], {"KeyConditionExpression": Key("PK").eq(pk) & Key("SK").begins_with("N#")}
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _live(item: dict, now: float) -> bool:
    return not item.get("removed") and not (item.get("ttl") and int(item["ttl"]) <= now)


def _order(item: dict) -> tuple[str, int, int]:
    """Newest first: posted date, then when we first saw it, then the board's own number. Ids of
    different sources are never compared as strings (that put same-day main-board posts last)."""
    raw = str(item.get("post_id") or str(item.get("SK", ""))[2:])
    return (str(item.get("posted_date", "")), int(item.get("first_seen") or 0), int(raw) if raw.isdigit() else 0)


def notices(table, source: str | None = None, with_archive: bool = False) -> list[dict]:
    """Notices of one source, or of every source (main board + departments) by default, newest
    first. Each row also carries its source as "_source" (dropped on the way out, see _out).
    with_archive adds the archived older list rows (archive.py) that aren't live here or taken down,
    each marked archived: search and get only."""
    key = source or "*"
    hit = _CACHE.get(key)
    if not hit or time.monotonic() - hit[0] >= CACHE_S:
        now = time.time()
        stored = [(src, i) for src in ((source,) if source else SOURCES) for i in _query_all(table, f"SRC#{src}")]
        items = [(src, i) for src, i in stored if _live(i, now)]
        items.sort(key=lambda pair: _order(pair[1]), reverse=True)
        rows = [{**public_view(i), "_source": src} for src, i in items]
        held = frozenset((src, str(i["SK"])[2:]) for src, i in stored if _live(i, now) or i.get("removed"))
        hit = _CACHE[key] = (time.monotonic(), rows, held)
    if not with_archive:
        return hit[1]
    old = [r for r in _archived_rows(table) if (not source or r["_source"] == source)
           and (r["_source"], r["_raw_id"]) not in hit[2]]
    return _merged(hit[1], old) if old else hit[1]


def _archived_rows(table) -> list[dict]:
    """The archive's rows as served (archived: true), newest first; cached ARCHIVE_CACHE_S."""
    hit = _CACHE.get("archive")
    if hit and time.monotonic() - hit[0] < ARCHIVE_CACHE_S:
        return hit[1]
    now = time.time()
    items = [i for i in archive.archived(table) if _live(i, now)]
    items.sort(key=_order, reverse=True)
    rows = [{**public_view(i), "archived": True, "_source": str(i["source"]), "_raw_id": str(i["post_id"])}
            for i in items]
    _CACHE["archive"] = (time.monotonic(), rows, frozenset())
    return rows


def _merged(live: list[dict], old: list[dict]) -> list[dict]:
    """Two newest-first lists as one, by posted date (an archived row is never newer than page 1, but a
    board's page 1 may hold old pinned posts)."""
    out, i, j = [], 0, 0
    while i < len(live) and j < len(old):
        if str(live[i]["posted_date"]) >= str(old[j]["posted_date"]):
            out.append(live[i])
            i += 1
        else:
            out.append(old[j])
            j += 1
    return out + live[i:] + old[j:]


def _out(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def _public_id(item: dict) -> str:
    """Main-board ids stay as they are; other sources get a prefix so ids never collide."""
    raw = str(item.get("post_id") or str(item["SK"])[2:])
    source = str(item.get("source") or NOTICE_SOURCE)
    return raw if source == NOTICE_SOURCE else f"{source}-{raw}"


def _today() -> date:
    return datetime.now(UTC).astimezone(KST).date()


def _body_read(item: dict) -> bool:
    """The page's text was read in full (extract.SETTLED: complete, body_only, privacy_skip), even if some of its
    images or files were skipped; or nothing is recorded (rows from before read records). Not while a read is
    partial, failed or pending."""
    read = item.get("read") if isinstance(item.get("read"), dict) else None
    return not read or (not extract.pending(read) and "retry_at" not in read and read.get("status") in extract.SETTLED)


def public_view(item: dict) -> dict:
    """Only fields meant for readers; internal flags (seed, hashes, ttl) stay in the table."""
    cid = str(item.get("category_id", ""))
    row = {
        "post_id": _public_id(item),
        "title": redact_text(str(item.get("title", ""))),
        "category": CATEGORY_LABEL.get(cid, cid),
        "category_id": cid,
        "department": redact_text(str(item.get("department", ""))),
        "posted_date": str(item.get("posted_date", "")),
        "updated_date": str(item.get("updated_date", "")),
        "pinned": bool(item.get("pinned")),
        "url": str(item.get("url", "")),
    }
    gaps = extract.read_gaps(item)  # read only in part: the original may hold more (a poster, a form)
    if extract.sure(item.get("extracted")) and _body_read(item):  # else title, link and dates only
        facts = extract.public_facts(item)
        deadline = extract.deadline_of(
            {"deadlines": [d for d in facts["deadlines"] if d["kind"] in extract.DEADLINE_KINDS]}, _today())
        row["deadline"] = deadline
        row["deadline_kind"] = deadline["kind"] if deadline else None
        row["extracted"] = facts
    if gaps:
        row["read"] = gaps
    return row


def _filter(rows: Iterable[dict], category: str | Iterable[str] | None, since: date | None, quiet: bool = True,
            sources: Iterable[str] | None = None, deadline_from: date | None = None,
            until: date | None = None) -> list[dict]:
    """quiet=False leaves out the FAQ (reference pages, never announced) unless asked for by category.
    sources keeps only rows of those sources ("kw-notice" is the main board). deadline_from keeps only
    rows whose deadline falls on that day or later; until keeps rows posted on that day or before. Departments without a board of their own (departments_of)
    keep their rows and the college-wide ones of their college's board."""
    ids = _category_ids(category)
    departments = departments_of(category) if isinstance(category, str) else frozenset()
    wanted = frozenset(sources) if sources is not None else None
    after = deadline_from.isoformat() if deadline_from else None
    last = until.isoformat() if until else None
    out = []
    for r in rows:
        if wanted is not None and r.get("_source", NOTICE_SOURCE) not in wanted:
            continue
        if ids is not None and r.get("category_id") not in ids:
            continue
        if departments and r.get("department") not in departments | {"", r.get("category")}:
            continue  # another department's post on the college board
        if ids is None and not quiet and r.get("category_id") in QUIET_CATEGORIES:
            continue
        if since and r["posted_date"] < since.isoformat():
            continue
        if last and r["posted_date"] > last:
            continue
        if after and not (r.get("deadline") and str(r["deadline"]["at"])[:10] >= after):
            continue
        out.append(r)
    return _own_copies(out, departments) if departments else out


def _own_copies(rows: list[dict], departments: frozenset[str]) -> list[dict]:
    """Of a notice the college board posted both college-wide and for one of `departments` (one source,
    so _fold_cross_posts keeps both), only the departments' copies."""
    own: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("department") in departments and (k := _fold_key(str(r.get("title", "")))):
            own.setdefault(k, []).append(r)
    return [r for r in rows if r.get("department") in departments or not any(
        _days_apart(r, mine) <= CROSS_POST_DAYS for mine in own.get(_fold_key(str(r.get("title", ""))), ()))]


def _fold_key(title: str) -> str:
    """The whole title without spaces and punctuation, bracket contents kept: "(학부)" and "(대학원)",
    "[1차]" and "[2차]" stay apart. A masked title ([REDACTED_NAME] 교수 특강) is never folded: the
    hidden names may differ."""
    if "[REDACTED_" in title:
        return ""
    return _NOT_WORD.sub("", title).casefold()


def _fold_cross_posts(rows: list[dict]) -> list[dict]:
    """Rows ready to go out (internal fields dropped). Of the same title posted by other boards within
    CROSS_POST_DAYS, the first is kept; the others go into its "also" (post ids) and "also_boards"
    (their board, department, date and link). Rows of one source are never folded together: a board
    posting the same title twice (aicon's per-school posts) means two notices."""
    kept: dict[str, tuple[dict, set[str]]] = {}
    out = []
    for r in rows:
        row, source = _out(r), str(r.get("_source") or NOTICE_SOURCE)
        k = _fold_key(str(row.get("title", "")))
        first = kept.get(k) if k else None
        if first is not None and source not in first[1] and _days_apart(first[0], row) <= CROSS_POST_DAYS:
            first[0].setdefault("also", []).append(row.get("post_id"))
            first[0].setdefault("also_boards", []).append({f: v for f, v in row.items() if f != "title"})
            first[1].add(source)
            continue
        if k and k not in kept:
            kept[k] = (row, {source})
        out.append(row)
    return out


def _days_apart(a: dict, b: dict) -> int:
    try:
        return abs((date.fromisoformat(str(a["posted_date"])) - date.fromisoformat(str(b["posted_date"]))).days)
    except (KeyError, ValueError):
        return CROSS_POST_DAYS + 1


def _limited(rows: list[dict], limit: int, max_limit: int = MAX_LIMIT) -> list[dict]:
    limit = max(1, min(limit, max_limit))
    folded, start = [], 0
    while len(folded) < limit and start < len(rows):  # fold within a window a bit larger than asked
        start += limit * 3
        folded = _fold_cross_posts(rows[:start])
    return folded[:limit]


def _deadline_from(deadline_after: date | None, open_only: bool) -> date | None:
    days = [d for d in (deadline_after, _today() if open_only else None) if d]
    return max(days, default=None)


def latest(table, category: str | Iterable[str] | None = None, limit: int = 10, include_pinned: bool = True,
           since: date | None = None, sources: Iterable[str] | None = None, max_limit: int = MAX_LIMIT, *,
           deadline_after: date | None = None, open_only: bool = False, until: date | None = None,
           year: int | None = None) -> list[dict]:
    """Newest notices. Every filter (category, since, until, year, sources, pinned, deadline) applies before the
    limit, which is at most max_limit (MAX_LIMIT; DEPARTMENT_LIMIT for the department boards' own queries).
    The archive is read only when until or year is given (older rows are what is asked for then)."""
    since, until = _window(since, until, year)
    rows = _filter(notices(table, with_archive=until is not None), category, since, quiet=False, sources=sources,
                   deadline_from=_deadline_from(deadline_after, open_only), until=until)
    if not include_pinned:
        rows = [r for r in rows if not r["pinned"]]
    return _limited(rows, limit, max_limit)


def search(table, query: str, category: str | Iterable[str] | None = None, since: date | None = None,
           limit: int = 20, sources: Iterable[str] | None = None, max_limit: int = MAX_LIMIT, *,
           deadline_after: date | None = None, open_only: bool = False, until: date | None = None,
           year: int | None = None, relax: bool = False) -> list[dict]:
    """The rows of search_info: what internal callers (the bridge, the Discord side) use. Exact matches only
    unless relax is asked for."""
    return search_info(table, query, category, since, limit, sources, max_limit, deadline_after=deadline_after,
                       open_only=open_only, until=until, year=year, relax=relax)["notices"]


def search_info(table, query: str, category: str | Iterable[str] | None = None, since: date | None = None,
                limit: int = 20, sources: Iterable[str] | None = None, max_limit: int = MAX_LIMIT, *,
                deadline_after: date | None = None, open_only: bool = False, until: date | None = None,
                year: int | None = None, relax: bool = False) -> dict:
    """Notices that have every word of query in their title, department and read facts together (_facts_text);
    those with every word in the title or department come first, each group newest first. Filters (category,
    since, until, year, sources, deadline) apply before the limit.

    relax (only where the answer carries the hints: the search_notices tool, /api/notices?relax=1): with fewer
    than FEW such rows, search_terms.plan reads the query the way students write it (synonyms, words run
    together, question words dropped) and adds the rows that match that way after the exact ones (_relaxed),
    each marked "match": "relaxed" so a caller that re-sorts can still tell them apart.
    Returns {"notices": rows, "relaxed": bool}, and after a relaxed try also "query_used", "dropped",
    "last_year" and "topic" (search_terms.Plan): relaxed is true when such rows were added."""
    since, until = _window(since, until, year)
    terms = [t.casefold() for t in query.split() if t.strip()]
    rows = _filter(notices(table, with_archive=bool(terms) or until is not None), category, since, quiet=bool(terms),
                   sources=sources, deadline_from=_deadline_from(deadline_after, open_only), until=until)
    titled, by_facts = [], []
    for r in rows:
        head = (r["title"] + " " + r["department"]).casefold()
        if all(t in head for t in terms):
            titled.append(r)
        elif all(t in head + " " + _facts_text(r) for t in terms):
            by_facts.append(r)
    exact = titled + by_facts
    info: dict = {"relaxed": False}
    if relax and terms and len(exact) < FEW:
        plan = search_terms.plan(query)
        found = [{**r, "match": "relaxed"} for r in _relaxed(rows, plan, exact)]
        info = {"relaxed": bool(found), "query_used": plan.used(), "dropped": list(plan.dropped),
                "last_year": plan.last_year, "topic": plan.topic()}
        exact += found
    return {"notices": _limited(exact, limit, max_limit), **info}


def _window(since: date | None, until: date | None, year: int | None) -> tuple[date | None, date | None]:
    """since/until narrowed to one calendar year when year is given."""
    if year is None:
        return since, until
    first, last = date(year, 1, 1), date(year, 12, 31)
    return max(since or first, first), min(until or last, last)


def _relaxed(rows: list[dict], plan: search_terms.Plan, exact: list[dict]) -> list[dict]:
    """Rows the exact match missed that plan's groups find in the squeezed title, department and board name
    (or read facts). With one or two groups every group must match; with more, all but one. Rows matching more
    groups come first, then those matching the words as written, then those with the dropped question words,
    then newest. When the exact match found anything, only rows matching every group are added."""
    groups = plan.groups
    if not groups:
        return []
    need = len(groups) if exact or len(groups) <= 2 else len(groups) - 1
    seen = {id(r) for r in exact}
    scored = []
    for i, r in enumerate(rows):
        if id(r) in seen:
            continue
        head = search_terms.squeeze(f"{r['title']} {r['department']} {r.get('category', '')}")
        text = head + "\n" + search_terms.squeeze(_facts_text(r))
        hit = [g for g in groups if any(a in text for a in g.alternatives)]
        if len(hit) < need:
            continue
        own = sum(1 for g in hit if g.alternatives[0] in head)
        bonus = sum(1 for w in plan.optional if w in head)
        scored.append(((-len(hit), -own, -bonus, i), r))
    scored.sort(key=lambda pair: pair[0])
    return [r for _, r in scored]


def _facts_text(row: dict) -> str:
    """The searchable part of a row's read facts: who it is for, the conditions, how to apply, the amount,
    the deadlines' wording and the summary. Taken from the row as served (public_view: extract.public_facts
    masks them once more), so search finds nothing a reader couldn't see; the contact line is left out."""
    facts = row.get("extracted")
    if not isinstance(facts, dict):
        return ""
    parts = [facts.get("target"), *(facts.get("eligibility") or []), facts.get("how_to_apply"), facts.get("amount"),
             *(d.get("text") for d in facts.get("deadlines") or [] if isinstance(d, dict)), facts.get("summary")]
    return " ".join(str(p) for p in parts if p).casefold()


def get(table, post_id: str) -> dict | None:
    wanted = str(post_id).strip()
    row = next((r for r in notices(table) if r["post_id"] == wanted), None) or next(
        (r for r in notices(table, with_archive=True) if r["post_id"] == wanted), None)
    return _out(row) if row else None


def categories(table) -> list[dict]:
    counts: dict[str, int] = {}
    for r in notices(table):
        counts[r["category_id"]] = counts.get(r["category_id"], 0) + 1
    return [{"category_id": cid, "category": label, "count": counts.get(cid, 0)} for cid, label in CATEGORY_LABEL.items()]


def clear_cache() -> None:
    _CACHE.clear()

