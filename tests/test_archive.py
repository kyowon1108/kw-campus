"""archive.py: older list pages, read once, found by search only."""

import importlib.util
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kwcampus import aicon, archive, collector, deptboards, politeness, public_data
from kwcampus.config import NOTICE_SOURCE
from kwcampus.fetch import FetchResult

_spec = importlib.util.spec_from_file_location("collector_admin",
                                               Path(__file__).parents[1] / "scripts" / "collector_admin.py")
admin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(admin)

NOW = datetime(2026, 12, 2, 16, 1, tzinfo=UTC)  # 01:01 KST: an archive minute
EE_PAGE = (Path(__file__).parent / "fixtures" / "dept_ee_list.html").read_text()  # normal rows 627, 632, 628
EE = next(b for b in deptboards.BOARDS if b.key == "ee")
EE_TARGET = next(t for t in archive.targets() if t.source == "dept-ee")


def _ok(html):
    return lambda url, **kw: FetchResult(html, None, 200)


class _Clock:
    """A run's clock that moves only when the run sleeps."""

    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at

    def sleep(self, s):
        self.at += timedelta(seconds=s)


def _archived(table):
    return [i for i in table.scan()["Items"] if i["PK"] == archive.ARCHIVE_PK]


def test_page_urls_per_engine():
    by = {t.source: t for t in archive.targets()}
    assert by["dept-ee"].url(3) == ("https://ee.kw.ac.kr/HTML/department/undergrad_info.php"
                                     "?BoardMode=list&BOARD_CODE=bachelor&CURRENT_PAGE=3")
    assert by["dept-career"].url(2) == "https://job.kw.ac.kr/community/notice.php?tpage=2"
    assert by["dept-sports"].url(2) == "https://sports.kw.ac.kr/community/notice.php?page=2&site_type=&make=&search="
    assert by["dept-chem"].url(2) == "https://chem.kw.ac.kr/board/department?page=2"
    assert by["aicon"].url(4) == "https://aicon.kw.ac.kr/administration/notice.php?page=4&site_type=&make=&search="
    assert by[NOTICE_SOURCE].url(2).endswith("tpage=2")
    assert {t.source for t in archive.targets()} >= {b.source for b in deptboards.BOARDS}


def test_a_page_goes_to_the_archive_only_and_counts_in_its_own_pool(aws):
    table = aws["public"]
    out = archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, _ok(EE_PAGE), since=date(2020, 1, 1))
    assert out == {"status": "ok", "source": "dept-ee", "page": 2, "written": 7}
    rows = _archived(table)
    assert {r["SK"] for r in rows} >= {"dept-ee#627", "dept-ee#646"} and all("seed" not in r for r in rows)
    assert not [i for i in table.scan()["Items"] if i["PK"] == "SRC#dept-ee"]  # nothing the dispatcher sees
    gate = politeness.state(table, EE.server)
    assert gate["archive_day_count"] == 1 and "day_count" not in gate  # the list runs' count is untouched
    state = archive.states(table)["dept-ee"]
    assert state["next_page"] == 3 and state["oldest"] == "2026-02-25"


def test_a_board_ends_when_a_page_brings_nothing_new_or_is_older_than_since(aws):
    table = aws["public"]
    archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, _ok(EE_PAGE), since=date(2020, 1, 1))
    later = NOW + timedelta(minutes=2)
    out = archive.step(table, EE_TARGET, archive.states(table)["dept-ee"], later, lambda: later, _ok(EE_PAGE),
                       since=date(2020, 1, 1))
    assert out["status"] == "done" and out["reason"] == "end"  # the engine repeated its last page
    c = _Clock(later)
    assert archive.collect(later, table, fetch=_ok(""), clock=c, sleep=c.sleep, run_s=1) != {"status": "all_done"}  # other boards still to go

    other = aws["public"]
    other.delete_item(Key={"PK": archive.STATE_PK, "SK": "dept-ee"})
    again = NOW + timedelta(minutes=4)
    out = archive.step(other, EE_TARGET, {}, again, lambda: again, _ok(EE_PAGE), since=date(2026, 6, 1))
    assert out["reason"] == "since"


def test_a_block_cools_the_server_down_and_the_board_goes_on_later(aws):
    table = aws["public"]
    out = archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, lambda url, **kw: FetchResult(None, "forbidden", 403))
    assert out["status"] == "blocked" and politeness.state(table, EE.server)["blocks"] == 1
    assert "done" not in archive.states(table).get("dept-ee", {})


def test_collect_asks_each_server_once_and_stops_when_all_are_done(aws, monkeypatch):
    table, asked = aws["public"], []

    def fetch(url, **kw):
        asked.append(url)
        return FetchResult("", None, 200)  # no rows: each first board ends at once

    c = _Clock(NOW)
    out = archive.collect(NOW, table, fetch=fetch, clock=c, sleep=c.sleep, run_s=1)
    servers = {t.server for t in archive.targets()}
    assert len(asked) == len(servers) == out["retry"]
    for source in [t.source for t in archive.targets()]:
        table.put_item(Item={"PK": archive.STATE_PK, "SK": source, "done": True})
    assert archive.collect(NOW + timedelta(minutes=2), table, fetch=fetch) == {"status": "all_done"}


def test_a_run_asks_each_server_every_thirty_seconds_and_none_near_the_list_runs(aws):
    table, asked = aws["public"], []
    t = [NOW]

    def fetch(url, **kw):
        asked.append((t[0], url))
        t[0] += timedelta(seconds=1)
        return FetchResult(EE_PAGE.replace("UID=6", f"UID={len(asked)}6") if "ee.kw" in url else "", None, 200)

    def sleep(s):
        t[0] += timedelta(seconds=s)

    archive.collect(NOW, table, fetch=fetch, clock=lambda: t[0], sleep=sleep)
    e1 = {b.host for b in deptboards.BOARDS if b.server == EE.server}
    times = [at for at, url in asked if url.split("/")[2] in e1]
    assert len(times) == 2 and timedelta(seconds=30) <= times[1] - times[0] < timedelta(seconds=33)
    assert politeness.state(table, EE.server)["archive_day_count"] == 2
    asked.clear()
    quiet = NOW + timedelta(minutes=7)  # 01:08 KST
    assert archive.collect(quiet, table, fetch=fetch, clock=lambda: quiet, sleep=sleep) == {"quiet": True}
    assert asked == []

def test_the_collector_runs_the_archive_phase(aws, monkeypatch):
    monkeypatch.setattr(collector.params, "is_true", lambda name: True)
    monkeypatch.setattr(collector.archive, "collect", lambda now, table, **kw: {"x": 1})
    assert collector.handler({"phase": "archive"}, None) == {"archive": {"x": 1}}


def test_aicon_board_rows_keep_the_widgets_ids_and_school():
    page = (Path(__file__).parent / "fixtures" / "dept_sports_list.html").read_text()
    page = page.replace("page=1\"> 2026학년도 2학기", "page=1\">로봇학부 2026학년도 2학기")
    rows = archive._parse_aicon(page)
    first = next(r for r in rows if r.duid == "68")
    assert first.department == "로봇학부" and first.title.startswith("2026학년도 2학기")
    assert first.source_url == f"https://{aicon.HOST}/administration/notice.php?admin_mode=read&no=68"
    assert all(r.category_id == "dept-aicon" for r in rows)
    assert {r.department for r in rows if r.duid != "68"} == {aicon.CATEGORY_NAME}


def test_search_finds_archived_rows_latest_does_not(aws, monkeypatch):
    table = aws["public"]
    monkeypatch.setattr(deptboards, "BOARDS", (EE,))
    archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, _ok(EE_PAGE), since=date(2020, 1, 1))
    deptboards.collect(NOW, table, fetch=_ok(EE_PAGE.replace("UID=627", "UID=999")))  # page 1 has 646 live
    public_data.clear_cache()
    found = public_data.search(table, "", sources=["dept-ee"], limit=50)
    assert not any(r.get("archived") for r in found)  # no words: no archive
    title = next(i["title"] for i in _archived(table) if i["SK"] == "dept-ee#627")
    hits = public_data.search(table, title, limit=50)
    ids = [r["post_id"] for r in hits]
    assert "dept-ee-627" in ids and ids.count("dept-ee-646") <= 1
    row = next(r for r in hits if r["post_id"] == "dept-ee-627")
    assert row["archived"] is True and "_raw_id" not in row
    assert not any(r.get("archived") for r in public_data.latest(table, limit=50))
    assert public_data.get(table, "dept-ee-627")["archived"] is True


def test_takedown_removes_the_archived_row_and_keeps_it_out(aws):
    public, delivery = aws["public"], aws["delivery"]
    archive.step(public, EE_TARGET, {}, NOW, lambda: NOW, _ok(EE_PAGE), since=date(2020, 1, 1))
    admin.takedown(public, delivery, "dept-ee-627", apply=True, send=None, token=None, now=NOW)
    assert "Item" not in public.get_item(Key={"PK": archive.ARCHIVE_PK, "SK": "dept-ee#627"})
    tomb = public.get_item(Key={"PK": "SRC#dept-ee", "SK": "N#627"})["Item"]
    assert tomb["removed"] is True and tomb["seed"] is True
    public_data.clear_cache()
    assert public_data.get(public, "dept-ee-627") is None
    public.delete_item(Key={"PK": archive.STATE_PK, "SK": "dept-ee"})
    archive._REMOVED.clear()  # a new run (collect clears it)
    later = NOW + timedelta(minutes=2)
    archive.step(public, EE_TARGET, {}, later, lambda: later, _ok(EE_PAGE), since=date(2020, 1, 1))
    assert "Item" not in public.get_item(Key={"PK": archive.ARCHIVE_PK, "SK": "dept-ee#627"})


def test_every_stored_notice_keeps_an_archive_copy_that_follows_edits(aws, monkeypatch):
    table = aws["public"]
    monkeypatch.setattr(deptboards, "BOARDS", (EE,))
    deptboards.collect(NOW, table, fetch=_ok(EE_PAGE))
    copy = table.get_item(Key={"PK": archive.ARCHIVE_PK, "SK": "dept-ee#646"})["Item"]
    assert copy["url"].endswith("UID=646") and "extracted" not in copy and "seed" not in copy
    title = table.get_item(Key={"PK": "SRC#dept-ee", "SK": "N#646"})["Item"]["title"]
    edited = EE_PAGE.replace(title, "고친 제목 안내", 1)
    deptboards.collect(NOW + timedelta(hours=5), table, fetch=_ok(edited))
    assert table.get_item(Key={"PK": archive.ARCHIVE_PK, "SK": "dept-ee#646"})["Item"]["title"] == "고친 제목 안내"


def test_copy_live_fills_the_archive_once_without_overwriting(aws):
    table = aws["public"]
    table.put_item(Item={"PK": "SRC#dept-ee", "SK": "N#5", "source": "dept-ee", "post_id": "5", "title": "옛 글",
                         "posted_date": "2026-09-01", "url": "u"})
    table.put_item(Item={"PK": "SRC#dept-ee", "SK": "N#6", "source": "dept-ee", "post_id": "6", "title": "",
                         "removed": True})
    assert archive.copy_live(table, ["dept-ee"], NOW) == 1
    assert archive.copy_live(table, ["dept-ee"], NOW) == 0
    assert {i["SK"] for i in _archived(table)} == {"dept-ee#5"}


def test_hard_block_pauses_the_server_empty_pages_need_three_runs(aws):
    table = aws["public"]
    out = archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, lambda url, **kw: FetchResult(None, "forbidden", 403))
    assert out["status"] == "blocked"
    paused = archive.states(table)[f"server#{EE.server}"]
    assert int(paused["paused_until"]) > NOW.timestamp() + 6 * 86400
    other = next(t for t in archive.targets() if t.source == "dept-chss")
    state, t = {}, NOW
    for n in range(3):
        t += timedelta(minutes=1)
        out = archive.step(table, other, state, t, lambda at=t: at, _ok("<html><body>점검 중</body></html>"))
        state = archive.states(table)["dept-chss"]
    assert out["status"] == "done" and state["fails"] == 2 and state["done_reason"] == "no_rows"


def test_a_page_of_pinned_rows_only_moves_on(aws):
    table = aws["public"]
    pinned = EE_PAGE.replace('<td class="num">', '<td class="num">공지<!--')  # every number cell unreadable
    state = {}
    out = archive.step(table, EE_TARGET, state, NOW, lambda: NOW, _ok(pinned))
    assert out["status"] == "ok" and archive.states(table)["dept-ee"]["next_page"] == 3


def test_a_transient_failure_pauses_the_archive_only_never_the_collectors(aws):
    """A flaky old page (no connection, 5xx, a slow answer) must not cool the server down for the live list
    runs: the archive keeps its own count and pause, doubling, and a good page clears it."""
    table = aws["public"]
    for n, reason in enumerate(("transport_failure", "server_error", "slow"), 1):
        state = archive.states(table).get(f"server#{EE.server}", {})
        at = NOW + timedelta(minutes=n)
        out = archive.step(table, EE_TARGET, {}, at, lambda at=at: at,
                           lambda url, r=reason, **kw: FetchResult(None, r, 503 if r == "server_error" else None),
                           server_state=state)
        assert out == {"status": "blocked", "source": "dept-ee", "reason": reason}
        gate = politeness.state(table, EE.server)
        assert "cooldown_until" not in gate and not gate.get("soft") and not gate.get("blocks")
        paused = archive.states(table)[f"server#{EE.server}"]
        wait = archive.SOFT_PAUSE_START * 2 ** (n - 1)
        assert paused["soft"] == n and int(paused["paused_until"]) == int((at + wait).timestamp())
        assert politeness.acquire(table, EE.server, at + timedelta(minutes=1), daily_cap=99).granted  # live run
        table.update_item(Key={"PK": f"ORIGIN#{EE.server}", "SK": "STATE"}, UpdateExpression="REMOVE next_at")
    later = NOW + timedelta(hours=8)
    out = archive.step(table, EE_TARGET, {}, later, lambda: later, _ok(EE_PAGE), since=date(2020, 1, 1),
                       server_state=archive.states(table)[f"server#{EE.server}"])
    assert out["status"] == "ok" and "soft" not in archive.states(table)[f"server#{EE.server}"]


def test_the_soft_pause_is_capped_and_skips_the_server_in_a_run(aws):
    table = aws["public"]
    table.put_item(Item={"PK": archive.STATE_PK, "SK": f"server#{EE.server}", "soft": 9, "paused_until": 0})
    archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, lambda url, **kw: FetchResult(None, "slow", None),
                 server_state=archive.states(table)[f"server#{EE.server}"])
    paused = archive.states(table)[f"server#{EE.server}"]
    assert int(paused["paused_until"]) == int((NOW + archive.SOFT_PAUSE_MAX).timestamp())
    asked = []
    c = _Clock(NOW + timedelta(minutes=1))
    archive.collect(c.at, table, fetch=lambda url, **kw: asked.append(url) or FetchResult("", None, 200), clock=c,
                    sleep=c.sleep, run_s=1)
    e1 = {b.host for b in deptboards.BOARDS if b.server == EE.server}
    assert asked and not [u for u in asked if u.split("/")[2] in e1]


def test_a_hard_block_still_cools_the_shared_gate(aws):
    table = aws["public"]
    archive.step(table, EE_TARGET, {}, NOW, lambda: NOW, lambda url, **kw: FetchResult(None, "rate_limit", 429))
    gate = politeness.state(table, EE.server)
    assert gate["blocks"] == 1 and int(gate["cooldown_until"]) > NOW.timestamp()
