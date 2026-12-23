"""The archive: older pages of each board, read once, so search finds last year's notices too.

The list runs read page 1 only, and a notice leaves kw-public 120 days after its last change (NOTICE_TTL).
So "운해장학재단" a year ago, or how a scholarship went the year before, was never there to find. The archive
reads each board's pages 2, 3, ... back to SINCE, one page per server per run, and keeps what the list shows:
title (masked like any other), board, department, posted date and link. No page is read, nothing goes to
Discord, no reminder or extraction ever sees it: rows live under their own partition key (ARCHIVE), which the
dispatcher, the sweep, the page runs and latest() never query. Only search (public_data.search) and get()
add them, marked archived.

Runs as the collector's "archive" phase (infra: RUN_HOURS every night, every minute 1-7 of every ten); each run stays about
50 s and asks each server again as soon as its gate opens, every 30 s (GAP: the owner's call, 2026-12-02). No other collector run starts in those
hours, and no archive request starts from minute 8, so the collector (concurrency 1) is free for the others. Each request asks the server's gate (pool "archive": its own day count, a 30 s gap, the same
cool-down and off switch), so a server sees at most two archive requests a minute and only while no
collector needs it. A hard block (403, 429, a challenge) is recorded on that gate and pauses the archive there
for PAUSE; a transient failure pauses only the archive (SOFT_PAUSE_START doubling), never the collectors. Same kill switch as the collector. A board is done when a page brings
nothing older (past its last page some engines repeat the last page or show none) or its newest normal row
is older than SINCE; a done board is never asked again. Once every board is done each run is a single
DynamoDB read.

Which boards: the main notice board, every department/office board (deptboards.BOARDS) and the
인공지능융합대학 board behind the widget (aicon), whose page 1 is all pinned posts. The Wix feeds, 총동문회,
총학생회, 현장실습, the 취업게시판 and the FAQ are left out (feeds and small boards hold their history on
page 1 already, or not at all).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from botocore.exceptions import ClientError

from kwcampus import aicon, deptboards, politeness, store
from kwcampus.config import KST, NOTICE_SOURCE
from kwcampus.fetch import WORST_CASE_S, empty_reason, fetch_list_page
from kwcampus.kwnotice.domain import NoticeSummary
from kwcampus.kwnotice.list_parser import parse_list_soup
from kwcampus.kwnotice.parsing_shared import boundary_or_issue, soup_from_boundary
from kwcampus.kwnotice.redaction import REDACTION_LEVEL
from kwcampus.kwnotice.source import NOTICE_HOST, build_list_url
from kwcampus.kwnotice.values import SourceURL
from kwcampus.obs import log, metrics

ARCHIVE_PK = store.ARCHIVE_PK
STATE_PK = "ARCHIVE#STATE"
SINCE = date(2022, 3, 1)  # four school years back: what current students ask "last year" about
KEEP = store.ARCHIVE_KEEP  # an archived row's ttl, from when it was read
PAUSE = timedelta(days=7)  # the archive's own wait on a server after a hard block (403, 429, a challenge)
# A transient failure (no connection, a timeout, a 5xx) pauses the archive alone on that server: this long the
# first time, doubling up to SOFT_PAUSE_MAX. The shared gate is left alone, so the live collectors keep their turn.
SOFT_PAUSE_START = timedelta(minutes=30)
SOFT_PAUSE_MAX = timedelta(hours=6)
TRANSIENT = frozenset({"transport_failure", "server_error", "slow"})
FAILS_TO_END = 3  # empty or broken pages in a row before a board counts as ended
MAX_ERRORS = 5  # a board whose step keeps raising is left alone after this many
DAILY_CAP = 1200  # archive requests a server a day: a safety stop (two a minute, 7 minutes in 10, five hours, is 420)
GAP = timedelta(seconds=30)  # between two archive requests to one server (the owner's call, 2026-12-02)
RUN_S = 50  # a run (one a minute) keeps asking for this long; the next one starts at the next minute
POLL_S = 2  # how often a run looks again while every gate is still closed
MAX_LOOPS = 200  # a safety stop for a run whose clock doesn't move
RUN_HOURS = (1, 5)  # KST, first and last hour of the nightly schedule (infra ARCHIVE_SCHEDULES)
QUIET_FROM_MINUTE = 8  # of every ten: no archive request starts from here (infra starts runs on minutes 1-7)
MAX_PAGES = 1500  # a safety stop for a board whose pages never end (logged)


@dataclass(frozen=True)
class Target:
    source: str
    server: str  # the politeness gate's key
    url: Callable[[int], str]
    parse: Callable[[str], list[NoticeSummary]]


def _board_url(board: deptboards.Board, page: int) -> str:
    base = f"https://{board.host}{board.path}"
    if board.group == "A":
        if board.code:
            return f"{base}?BoardMode=list&BOARD_CODE={board.code}&CURRENT_PAGE={page}"
        return f"{base}?tpage={page}"  # 경력개발팀
    if board.group == "B":
        return f"{base}?page={page}&site_type=&make=&search="
    return f"{base}?page={page}"


def _board_target(board: deptboards.Board) -> Target:
    return Target(board.source, board.server, lambda page: _board_url(board, page),
                  lambda html: deptboards.parse_board(html, board))


AICON_BOARD = deptboards.Board("aicon", aicon.CATEGORY_NAME, aicon.HOST, "/administration/notice.php", "",
                               server=aicon.SERVER, group="B")


def _parse_aicon(html: str) -> list[NoticeSummary]:
    """The board shows the school before the title, as the widget does; it goes to department, and ids and
    links are the widget's (same "no"), so a notice the widget brought is the same row."""
    out = []
    for n in deptboards.parse_board(html, AICON_BOARD):
        school = next((s for s in aicon.SCHOOLS if n.title.startswith(s)), "")
        title = n.title[len(school):].strip() if school else n.title
        out.append(NoticeSummary(
            duid=n.duid, title=title or n.title, category_id=n.category_id, category_name=n.category_name,
            posted_date=n.posted_date, updated_date=n.updated_date, department=school or aicon.CATEGORY_NAME,
            source_url=SourceURL(f"https://{aicon.HOST}/administration/notice.php?admin_mode=read&no={n.duid}"),
            attachments_present=False, pinned=n.pinned))
    return out


def _parse_main(html: str) -> list[NoticeSummary]:
    boundary, _ = boundary_or_issue(html)
    return list(parse_list_soup(soup_from_boundary(boundary)).records) if boundary is not None else []


def targets() -> list[Target]:
    return [Target(NOTICE_SOURCE, NOTICE_HOST, lambda page: str(build_list_url(page)), _parse_main),
            *(_board_target(b) for b in deptboards.BOARDS),
            Target(aicon.SOURCE, aicon.SERVER, lambda page: _board_url(AICON_BOARD, page), _parse_aicon)]


def _state_key(source: str) -> dict[str, str]:
    return {"PK": STATE_PK, "SK": source}


def states(table) -> dict[str, dict]:
    items, kwargs = [], {"KeyConditionExpression": "PK = :pk", "ExpressionAttributeValues": {":pk": STATE_PK}}
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return {str(i["SK"]): i for i in items}
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def item(source: str, n: NoticeSummary, now: datetime) -> dict[str, object]:
    return {
        "PK": ARCHIVE_PK, "SK": f"{source}#{n.duid}", "source": source, "post_id": str(n.duid),
        "title": n.title, "title_key": store.title_key(n.title), "category_id": n.category_id,
        "department": n.department, "posted_date": n.posted_date.isoformat(),
        "updated_date": n.updated_date.isoformat(), "url": str(n.source_url), "pinned": n.pinned,
        "norm_v": REDACTION_LEVEL, "archived_at": int(now.timestamp()), "ttl": int((now + KEEP).timestamp()),
    }


_REMOVED: dict[str, set[str]] = {}  # per run (collect clears it)


def _removed(table, source: str) -> set[str]:
    """Post ids taken down (collector_admin takedown): their tombstones stay in the source's partition.
    Read once a run per board."""
    if source in _REMOVED:
        return _REMOVED[source]
    ids, kwargs = set(), {"KeyConditionExpression": "PK = :pk AND begins_with(SK, :n)",
                          "FilterExpression": "removed = :t",
                          "ExpressionAttributeValues": {":pk": store.source_pk(source), ":n": "N#", ":t": True},
                          "ProjectionExpression": "SK"}
    while True:
        page = table.query(**kwargs)
        ids.update(str(i["SK"])[2:] for i in page["Items"])
        if "LastEvaluatedKey" not in page:
            _REMOVED[source] = ids
            return ids
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def store_rows(table, source: str, rows: list[NoticeSummary], now: datetime) -> int:
    """Write rows not yet archived (an archived row is never rewritten) and not taken down. Returns how many."""
    removed, written = _removed(table, source), 0
    for n in rows:
        if str(n.duid) in removed:
            continue
        try:
            table.put_item(Item=item(source, n, now), ConditionExpression="attribute_not_exists(PK)")
            written += 1
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
    return written


def _finish(table, source: str, reason: str, **fields: object) -> dict[str, object]:
    names = {f"#f{i}": k for i, k in enumerate(fields)}
    values = {f":f{i}": v for i, v in enumerate(fields.values())}
    sets = "".join(f", #f{i} = :f{i}" for i in range(len(fields)))
    kwargs = {"ExpressionAttributeNames": names} if names else {}
    table.update_item(Key=_state_key(source), UpdateExpression=f"SET done = :t, done_reason = :r{sets}",
                      ExpressionAttributeValues={":t": True, ":r": reason, **values}, **kwargs)
    log("archive_done", source=source, reason=reason)
    return {"status": "done", "source": source, "reason": reason}


def _pause_key(server: str) -> dict[str, str]:
    return {"PK": STATE_PK, "SK": f"server#{server}"}


def _note_fail(table, source: str, state: dict, reason: str, page: int) -> dict[str, object]:
    """A page that came back with no rows (the end of the board, a maintenance page, a changed layout) or a
    problem of this page only (404, a redirect): the board ends only after FAILS_TO_END in a row, a run apart."""
    fails = int(state.get("fails", 0)) + 1
    if fails >= FAILS_TO_END:
        return _finish(table, source, reason, last_page=page)
    table.update_item(Key=_state_key(source), UpdateExpression="SET fails = :f, last_fail = :r",
                      ExpressionAttributeValues={":f": fails, ":r": reason})
    return {"status": "retry", "source": source, "reason": reason}


def _soft_pause(table, server: str, now: datetime, reason: str, retry_after: int, server_state: dict) -> None:
    """A transient failure seen by the archive: its own counter and pause (ARCHIVE#STATE server#<server>), never
    the shared gate's cool-down, so a flaky old page can't hold back new-notice alerts."""
    soft = int(server_state.get("soft", 0)) + 1
    wait = min(SOFT_PAUSE_START * (2 ** (soft - 1)), SOFT_PAUSE_MAX)
    if retry_after > 0:
        wait = max(wait, min(timedelta(seconds=retry_after), PAUSE))
    table.put_item(Item={**_pause_key(server), "paused_until": int((now + wait).timestamp()), "reason": reason,
                         "soft": soft})


def step(table, target: Target, state: dict, now: datetime, clock: Callable[[], datetime], fetch=fetch_list_page,
         since: date = SINCE, server_state: dict | None = None) -> dict[str, object]:
    """One page of one board: ask the gate, read it, store its rows, move on or finish. `server_state` is the
    archive's own item for the server (server#<server>: pause, transient failures in a row)."""
    server_state = server_state or {}
    page = int(state.get("next_page", 2))
    if page > MAX_PAGES:
        log("archive_max_pages", source=target.source)
        return _finish(table, target.source, "max_pages")
    url = target.url(page)
    if not politeness.robots_allows(url):
        return _finish(table, target.source, "robots")
    permit = politeness.acquire(table, target.server, clock(), daily_cap=DAILY_CAP, by="archive", interval=GAP,
                                pool="archive")
    if not permit.granted:
        return {"status": "skipped", "source": target.source, "reason": permit.reason}
    encoding = next((b.encoding for b in deptboards.BOARDS if b.source == target.source), "utf-8")
    result = fetch(url, encoding=encoding, errors="replace")
    rows = target.parse(result.html) if result.html else []
    reason = result.block_reason or (None if rows else empty_reason(result.html))
    if reason in politeness.HARD:
        # a hard block cools the server down for the collectors too (the server said so), and pauses the
        # archive on that server for PAUSE, so the archive never walks the server into being switched off
        politeness.record_block(table, target.server, clock(), reason, result.retry_after)
        table.put_item(Item={**_pause_key(target.server), "paused_until": int((now + PAUSE).timestamp()),
                             "reason": reason})
        metrics(ArchiveBlocked=1)
        log("archive_blocked", source=target.source, page=page, reason=reason)
        return {"status": "blocked", "source": target.source, "reason": reason}
    if reason in TRANSIENT:
        _soft_pause(table, target.server, now, reason, result.retry_after, server_state)
        metrics(ArchiveBlocked=1)
        log("archive_blocked", source=target.source, page=page, reason=reason)
        return {"status": "blocked", "source": target.source, "reason": reason}
    if reason:  # no rows, or this page's own trouble
        log("archive_empty", source=target.source, page=page, reason=reason)
        return _note_fail(table, target.source, state, reason, page)
    politeness.record_success(table, target.server)
    if server_state.get("soft"):
        table.update_item(Key=_pause_key(target.server), UpdateExpression="REMOVE soft")
    normal = [n for n in rows if not n.pinned]
    ids = sorted(str(n.duid) for n in rows)
    previous = set(state.get("prev_ids") or [])
    written = store_rows(table, target.source, rows, now)
    metrics(ArchivePages=1, ArchiveRows=written)
    log("archive_page", source=target.source, page=page, rows=len(rows), normal=len(normal), written=written)
    if set(ids) <= previous:  # past the last page some engines show it (or its pinned rows) again
        return _finish(table, target.source, "end", last_page=page)
    oldest = min((n.posted_date for n in normal), default=None)
    if normal and max(n.posted_date for n in normal) < since:
        return _finish(table, target.source, "since", last_page=page, oldest=oldest.isoformat())
    table.update_item(
        Key=_state_key(target.source),
        UpdateExpression="SET next_page = :next, prev_ids = :ids, oldest = :old, fails = :zero, "
                         "row_count = if_not_exists(row_count, :zero) + :w",
        ExpressionAttributeValues={":next": page + 1, ":ids": ids, ":zero": 0, ":w": written,
                                   ":old": oldest.isoformat() if oldest else str(state.get("oldest", ""))})
    return {"status": "ok", "source": target.source, "page": page, "written": written}


def _quiet(at: datetime) -> bool:
    """Minutes 8 and 9 of every ten (and 0, when the other runs start): the collector runs one at a time
    (concurrency 1), so an archive run still going then would hold back a list or page run."""
    return at.astimezone(KST).minute % 10 not in range(1, QUIET_FROM_MINUTE)


def _waiting(table, source: str, now: datetime) -> bool:
    """The live collector's own off switch and back-off for this board (politeness.source_failed)."""
    state = table.get_item(Key={"PK": store.source_pk(source), "SK": "STATE"}).get("Item") or {}
    return politeness.source_waiting(state, now)


def collect(now: datetime, table, fetch=fetch_list_page, clock: Callable[[], datetime] | None = None,
            time_left: Callable[[], float] | None = None, since: date = SINCE, run_s: float = RUN_S,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, object]:
    """For run_s seconds (a run a minute), ask each server whose boards aren't done (and that isn't paused after
    a block) for a page of its first unfinished board as soon as its gate lets it (every GAP): targets() order,
    so a board finishes before the next starts. A board the live collector backs off, or one that keeps
    raising, is skipped."""
    clock = clock or (lambda: now)
    start, began = clock(), time.monotonic()
    out: dict[str, object] = {}
    counts: dict[str, int] = {}
    loops = 0
    _REMOVED.clear()
    while True:
        at = clock()
        if _quiet(at):
            out.setdefault("quiet", True)
            break
        loops += 1
        elapsed = max((at - start).total_seconds(), time.monotonic() - began)
        if elapsed >= run_s or loops > MAX_LOOPS or (time_left is not None and time_left() < WORST_CASE_S + 5):
            break
        done = states(table)
        stamp = int(at.timestamp())
        by_server: dict[str, Target] = {}
        left = False
        for t in targets():
            st = done.get(t.source, {})
            if st.get("done"):
                continue
            left = True
            if t.server in by_server or int(done.get(f"server#{t.server}", {}).get("paused_until", 0)) > stamp:
                continue
            if int(st.get("errors", 0)) >= MAX_ERRORS or _waiting(table, t.source, at):
                continue
            by_server[t.server] = t
        if not left:
            return out or {"status": "all_done"}
        asked = False
        for server, target in by_server.items():
            if int(politeness.state(table, server).get("next_at", 0)) > int(clock().timestamp()):
                continue  # its gate isn't free yet: next loop
            asked = True
            try:
                result = step(table, target, done.get(target.source, {}), now, clock, fetch, since,
                              server_state=done.get(f"server#{server}", {}))
            except Exception as e:  # noqa: BLE001 - one server's trouble must not cost the others their turn
                log("archive_error", source=target.source, error=e.__class__.__name__)
                metrics(ArchiveError=1)  # not CollectorCodeError: a stuck board must not page every minute
                table.update_item(Key=_state_key(target.source), UpdateExpression="ADD errors :one",
                                  ExpressionAttributeValues={":one": 1})
                result = {"status": "error"}
            status = str(result.get("status"))
            counts[status] = counts.get(status, 0) + 1
            if _quiet(clock()):
                break
        if not asked:
            sleep(POLL_S)
    out.update(counts)
    log("archive_run", **{k: v for k, v in out.items()})
    return out


def copy_live(table, sources: list[str], now: datetime) -> int:
    """Once, after the archive went in: copy every live notice already stored (page 1 of each board, which
    the backfill starts after) into the archive. From then on store.upsert keeps the copy itself."""
    written = 0
    for source in sources:
        kwargs = {"KeyConditionExpression": "PK = :pk AND begins_with(SK, :n)",
                  "ExpressionAttributeValues": {":pk": store.source_pk(source), ":n": "N#"}}
        while True:
            page = table.query(**kwargs)
            for i in page["Items"]:
                if not i.get("removed") and i.get("title"):
                    written += int(store.archive_copy(table, i, now, overwrite=False))
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return written


def archived(table) -> list[dict]:
    """Every archived row (ARCHIVE partition), only the fields search serves."""
    fields = ("SK", "source", "post_id", "title", "category_id", "department", "posted_date", "updated_date", "url",
              "pinned", "first_seen", "ttl", "removed")
    items, kwargs = [], {"KeyConditionExpression": "PK = :pk", "ExpressionAttributeValues": {":pk": ARCHIVE_PK},
                         "ProjectionExpression": ", ".join(f"#a{i}" for i in range(len(fields))),
                         "ExpressionAttributeNames": {f"#a{i}": f for i, f in enumerate(fields)}}
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
