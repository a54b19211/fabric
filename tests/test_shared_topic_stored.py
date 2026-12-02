"""多专题来源（europe_pmc：6 个专题计划）的对账条数。记录里存的入口是"(检索词) AND UPDATE_DATE:[起 TO 止]"（按时间窗读），
12-01 以前按整串比对不上计划的检索词，6 个计划都是 0；12-01 改成每行显示来源合计（不能相加）；12-02 起 entry_sql 剥掉时间窗，
每个专题按入口各数各的，6 行相加等于来源合计。不连库（库用替身）。"""

from fetch import coverage, reconcile
from fetch.catalog import WATCHES


class Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


def plans_of(source):
    return [(w["id"], w["request"]["source_id"], w["request"]["query"]) for w in WATCHES if w["request"]["source_id"] == source]


class FakeConn:
    def __init__(self, by_source, by_entry):
        self.by_source, self.by_entry = by_source, by_entry
        self.sql = []

    def execute(self, sql, params=None):
        text = str(sql)
        self.sql.append(text)
        return Result(self.by_entry if "AS entry" in text else self.by_source)


def window(query, first="2026-11-24", last="2026-12-01"):
    """fetch/windows.py 给 europe_pmc 拼的读取式子。"""
    return f"({query}) AND UPDATE_DATE:[{first} TO {last}]"


def test_the_window_is_stripped_back_to_the_plan_query():
    for _, _, query in plans_of("europe_pmc"):
        assert reconcile.topic_query(window(query)) == query
    assert reconcile.topic_query("https://www.cde.org.cn/main/news/listpage/x") == "https://www.cde.org.cn/main/news/listpage/x"
    assert reconcile.topic_query(None) is None
    inner = '("phase 3" OR "phase III") AND (randomized OR randomised)'  # 检索词自己带括号：只剥最外一层
    assert reconcile.topic_query(window(inner)) == inner


def test_entry_sql_strips_the_window_only_for_windowed_entries():
    sql = reconcile.entry_sql("v.")
    assert "regexp_replace" in sql and reconcile.WINDOW_SUFFIX_LIKE in sql and "v.payload" in sql
    assert sql.index(reconcile.WINDOW_SUFFIX_LIKE) < sql.index("regexp_replace")  # 先用 LIKE 筛，别的来源不走正则


def test_europe_pmc_is_counted_by_topic_and_the_topics_add_up():
    plans = plans_of("europe_pmc")
    assert len(plans) == 6 and not reconcile.SHARED_TOPIC_SOURCES
    by_entry = [("europe_pmc", query, n) for (_, _, query), n in zip(plans, (629, 3039, 361, 2614, 2151, 1876))]
    conn = FakeConn([], by_entry)
    got = reconcile.stored_counts(conn, plans)
    assert sum(got.values()) == 10670 and got[plans[0][0]] == 629
    assert any("regexp_replace" in s for s in conn.sql)  # 按入口数用的就是剥时间窗的式子


def test_stored_sum_adds_every_plan_now_nothing_is_shared():
    pmc, nmpa = plans_of("europe_pmc"), plans_of("nmpa")
    rows = [{"watch_id": w, "stored": 10} for w, _, _ in pmc] + [{"watch_id": w, "stored": 7} for w, _, _ in nmpa]
    assert reconcile.stored_sum(rows) == 10 * len(pmc) + 7 * len(nmpa)


def test_a_multi_plan_source_whose_records_match_their_plans_is_still_counted_by_entry():
    nmpa = plans_of("nmpa")
    entry = nmpa[0][2]
    got = reconcile.stored_counts(FakeConn([], [("nmpa", entry, 5)]), nmpa)
    assert got[nmpa[0][0]] == 5 and sum(got.values()) == 5


def test_no_plan_row_is_marked_shared_any_more():
    from fetch import source_refresh

    by_id = {w.id: w for w in source_refresh.catalog_watches()}
    for source in ("europe_pmc", "nmpa"):
        assert "stored_basis" not in coverage.mark_shared(by_id[plans_of(source)[0][0]], {"stored": 1})
