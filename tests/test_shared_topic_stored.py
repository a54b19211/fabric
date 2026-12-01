"""多专题来源（europe_pmc：6 个专题计划）的对账条数：记录里存的入口是文章网址，对不上任何一个计划的检索词，以前 6 个计划都显示 0。
现在按来源的不重复现行版本数计，每个计划行显示来源合计并标 stored_basis，加总用 stored_sum。不连库（库用替身）。"""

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

    def execute(self, sql, params=None):
        text = str(sql)
        return Result(self.by_entry if "AS entry" in text else self.by_source)


def test_every_topic_plan_of_europe_pmc_shows_the_source_total_not_zero():
    plans = plans_of("europe_pmc")
    assert len(plans) == 6
    got = reconcile.stored_counts(FakeConn([("europe_pmc", 10150)], []), plans)
    assert set(got.values()) == {10150}


def test_stored_sum_counts_a_shared_source_once_and_other_sources_by_plan():
    pmc, nmpa = plans_of("europe_pmc"), plans_of("nmpa")
    rows = [{"watch_id": w, "stored": 10150} for w, _, _ in pmc] + [{"watch_id": w, "stored": 7} for w, _, _ in nmpa]
    assert reconcile.stored_sum(rows) == 10150 + 7 * len(nmpa)


def test_a_multi_plan_source_whose_records_match_their_plans_is_still_counted_by_entry():
    nmpa = plans_of("nmpa")
    entry = nmpa[0][2]
    got = reconcile.stored_counts(FakeConn([], [("nmpa", entry, 5)]), nmpa)
    assert got[nmpa[0][0]] == 5 and sum(got.values()) == 5


def test_shared_plan_rows_are_marked_and_others_are_not():
    from fetch import source_refresh

    by_id = {w.id: w for w in source_refresh.catalog_watches()}
    shared = coverage.mark_shared(by_id[plans_of("europe_pmc")[0][0]], {"stored": 1})
    plain = coverage.mark_shared(by_id[plans_of("nmpa")[0][0]], {"stored": 1})
    assert shared["stored_basis"] == reconcile.SOURCE_TOTAL_NOTE and "stored_basis" not in plain
