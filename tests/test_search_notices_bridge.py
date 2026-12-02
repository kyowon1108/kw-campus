"""search_notices on the bridge: the same function as the public MCP, answering with hints that name the
bridge's own tools (school_guide), and the bridge's own reads (my_notices) leaving the log line alone.

Made-up titles and ids only; no KLAS, school servers or AWS (moto)."""

import test_bridge
from test_bridge import FakeDevice, oauth, register, tool

from kwcampus import public_data
from kwcampus.bridge import store

env = test_bridge.env


def _connected(env):
    c, device = env["client"], FakeDevice()
    register(c, device)
    store.add_connection(env["table"], device.uid, "conn-1", 2)
    _, tokens = oauth(c, device)
    return c, tokens["access_token"]


def test_bridge_search_answers_with_rows_and_hints(env):
    c, token = _connected(env)
    env["public"].put_item(Item={"PK": "SRC#kw-notice", "SK": "N#1", "source": "kw-notice", "post_id": "1",
                                 "title": "수강포기 신청 안내", "category_id": "academic", "department": "교육지원팀",
                                 "posted_date": "2026-11-02", "updated_date": "2026-11-02", "pinned": False,
                                 "url": "https://www.kw.ac.kr/1"})
    public_data.clear_cache()
    found = tool(c, token, "search_notices", query="드랍 언제까지")["structuredContent"]
    assert [r["post_id"] for r in found["notices"]] == ["1"] and found["relaxed"] is True
    zero = tool(c, token, "search_notices", query="졸작 기간")["structuredContent"]
    assert zero["notices"] == [] and zero["tried"] == ["졸작(졸업작품)"]
    assert "school_guide" in zero["next"] and 'academic_calendar(query="졸업작품")' in zero["next"]
