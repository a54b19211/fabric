"""fetch/topic_hits.py 在真实 PostgreSQL 上（隔离 schema）：同一篇文章被两个专题各读一次、另一篇只被一个专题读到。不联网。"""

from integration_records import _epmc, _fetch, pg, pg_engine  # noqa: F401  -- 复用隔离库夹具

from fetch import topic_hits
from fetch.catalog import WATCHES

QUERIES = [w["request"]["query"] for w in WATCHES if w["request"]["source_id"] == "europe_pmc"]
PLAN = {w["request"]["query"]: w["id"] for w in WATCHES if w["request"]["source_id"] == "europe_pmc"}


def test_an_article_read_by_two_topics_shows_both_and_a_reread_counts_but_adds_no_version(pg):
    a, b = QUERIES[0], QUERIES[1]
    first = _fetch("europe_pmc", "MED:1", _epmc(native="1"), "th-1", query=a).version_ids[0]
    again = _fetch("europe_pmc", "MED:1", _epmc(native="1"), "th-2", query=b).version_ids[0]
    only = _fetch("europe_pmc", "MED:2", _epmc(native="2"), "th-3", query=a).version_ids[0]
    assert first == again  # 内容没变：同一个版本，不另存
    with pg.begin() as conn:
        got = topic_hits.topics_of(conn, "europe_pmc", [first, only])
    assert sorted(i["plan"] for i in got[first]) == sorted([PLAN[a], PLAN[b]])
    assert [i["plan"] for i in got[only]] == [PLAN[a]] and got[only][0]["reads"] == 1
