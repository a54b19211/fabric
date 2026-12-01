"""M46：名单 → 清单（ops/sync_listed.py）。不连库、不出网（脚本本来就不发外站请求，这里用小名单和假的原有名单）。"""
import json

import pytest

from fetch import listed
from ops import sync_listed

BUILTIN_HK = [{"code": "00013", "name": "和黃醫藥", "stock_id": 1000001102}, {"code": "06618", "name": "京東健康", "stock_id": 5},
              {"code": "86618", "name": "京東健康－Ｒ", "stock_id": 6}, {"code": "00241", "name": "阿里健康", "stock_id": 428}]
BUILTIN_US = ["PFE", "ONC"]
CATS = {"HKEX": {"00013": "药企", "06618": "健康服务", "86618": "重复柜台", "00241": "健康服务"}, "US": {"PFE": "药企", "ONC": "药企"}}


def row(**given):
    base = {"name_cn": "某公司", "name_en": "Some Co", "aliases": [], "exchange": "HKEX", "code": "02228", "category": "药企",
            "cik": None, "hkex_stock_id": None, "cninfo_org_id": None, "subsidiaries": [], "source": "product_table"}
    return {**base, **given}


def atlas(*rows, version="l1.20261202.1"):
    return {"version": version, "orgs": list(rows), "builtin_categories": CATS}


def make(*rows, previous=None, **kw):
    return sync_listed.build(atlas(*rows), BUILTIN_HK, BUILTIN_US, previous, **kw)


def test_builtin_companies_stay_and_get_their_category_and_the_rmb_counter_is_marked_a_duplicate():
    formal, extra, report = make()
    by = {c["code"]: c for c in formal["hkex"]}
    assert sorted(by) == ["00013", "00241", "06618", "86618"] and by["00013"]["name"] == "和黃醫藥" and by["00013"]["from"] == "builtin"
    assert by["00241"]["category"] == "健康服务" and by["86618"]["category"] == "重复柜台" and by["86618"]["rmb_counter_of"] == "06618"
    assert "rmb_counter_of" not in by["06618"]
    assert [c["ticker"] for c in formal["sec"]] == ["ONC", "PFE"] and all(c["cik"] is None for c in formal["sec"])
    assert formal["version"] == "l1.20261202.1" and extra["hkex"] == [] and extra["sec"] == [] and report["requests"] == 0


def test_new_companies_with_a_stock_id_are_read_and_those_without_wait_in_pending_and_the_extra_list_holds_only_the_new():
    formal, extra, report = make(
        row(name_cn="恒瑞", code="01276", hkex_stock_id=7), row(name_cn="先声", code="02096"),
        row(name_cn="再鼎", exchange="NASDAQ", code="ZLAB", cik="1668"), row(name_cn="恒瑞A", exchange="SSE", code="600276"),
        row(name_cn="北交", exchange="BSE", code="920047"), row(name_cn="英矽", exchange="NASDAQ", code="PFE", cik="78003"))
    assert [c["code"] for c in formal["hkex"]] == ["00013", "00241", "01276", "06618", "86618"]
    assert formal["pending_stock_id"] == [{"code": "02096", "name_cn": "先声"}] and report["pending"] == 1
    assert [c["code"] for c in extra["hkex"]] == ["01276"] and [c["ticker"] for c in extra["sec"]] == ["ZLAB"]
    assert extra["version"] == "l1.20261202.1+extra"
    assert {c["ticker"]: c["cik"] for c in formal["sec"]} == {"ONC": None, "PFE": "78003", "ZLAB": "1668"}
    assert formal["cninfo"] == [{"code": "600276", "name_cn": "恒瑞A", "exchange": "SSE", "cninfo_org_id": None, "category": "药企"}]
    assert report["skipped_bse"] == 1 and report["hkex"] == 5 and report["sec"] == 3 and report["cninfo"] == 1


def test_the_readers_in_fetch_listed_accept_the_generated_files(tmp_path, monkeypatch):
    formal, extra, _ = make(row(name_cn="恒瑞", code="01276", hkex_stock_id=7), row(name_cn="恒瑞A", exchange="SSE", code="600276"),
                            row(name_cn="再鼎", exchange="NASDAQ", code="ZLAB"))
    for name, data in (("formal.json", formal), ("extra.json", extra)):
        (tmp_path / name).write_text(sync_listed.dump(data), encoding="utf-8")
    monkeypatch.setenv(listed.ENV, str(tmp_path / "formal.json"))
    assert listed.version() == "l1.20261202.1" and [c["code"] for c in listed.hkex_companies()][:3] == ["00013", "00241", "01276"]
    assert all(c.get("stock_id") for c in listed.hkex_companies())  # 没 stock_id 的不进 hkex 段
    assert [c["ticker"] for c in listed.sec_companies()] == ["ONC", "PFE", "ZLAB"] and listed.cninfo_companies()[0]["code"] == "600276"
    monkeypatch.setenv(listed.ENV, str(tmp_path / "extra.json"))
    assert listed.version().endswith("+extra") and [c["code"] for c in listed.hkex_companies()] == ["01276"]
    assert [c["ticker"] for c in listed.sec_companies()] == ["ZLAB"]


def test_stock_id_comes_from_the_builtin_list_and_a_three_way_difference_is_reported_not_overwritten():
    formal, _, report = make(row(name_cn="和黄", code="00013", hkex_stock_id=999), row(name_cn="阿里", code="00241", hkex_stock_id=428),
                             row(name_cn="恒瑞", code="01276"))
    assert {c["code"]: c["stock_id"] for c in formal["hkex"]}["00013"] == 1000001102
    assert report["conflicts"] == [{"code": "00013", "builtin_or_previous": 1000001102, "atlas": 999}]
    assert report["patch_for_atlas"] == []
    # 名单里没填 stock_id、原有名单里有的：打印补丁让人贴回
    _, _, report = make(row(name_cn="阿里", code="00241"))
    assert report["patch_for_atlas"] == [{"code": "00241", "hkex_stock_id": 428}]


def test_an_inactive_company_is_dropped_and_a_shrinking_list_is_refused_otherwise():
    formal, _, _ = make(row(name_cn="阿里", code="00241", active=False))
    assert "00241" not in {c["code"] for c in formal["hkex"]}
    previous = {"hkex": [{"code": "01276", "stock_id": 7}], "sec": [{"ticker": "ZLAB", "cik": None}]}
    with pytest.raises(sync_listed.SyncError, match="01276"):
        make(previous=previous)
    formal, _, _ = make(previous=previous, allow_drop=True)
    assert "01276" not in {c["code"] for c in formal["hkex"]}


def test_a_missing_or_unknown_category_stops_the_sync():
    broken = atlas()
    broken["builtin_categories"] = {"HKEX": {"00013": "药企"}, "US": {}}
    with pytest.raises(sync_listed.SyncError, match="没有类别"):
        sync_listed.build(broken, BUILTIN_HK, BUILTIN_US, None)
    with pytest.raises(sync_listed.SyncError, match="糖果"):
        make(row(code="01276", hkex_stock_id=7, category="糖果"))


def test_same_input_same_bytes_and_a_rerun_changes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sync_listed, "builtin_lists", lambda: (BUILTIN_HK, BUILTIN_US))
    source = tmp_path / "listed_pharma.json"
    source.write_text(json.dumps(atlas(row(name_cn="恒瑞", code="01276", hkex_stock_id=7), row(name_cn="先声", code="02096"))),
                      encoding="utf-8")
    out, extra = tmp_path / "out" / "listed_companies.json", tmp_path / "extra.json"
    args = ["--from-file", str(source), "--out", str(out), "--extra-out", str(extra)]
    assert sync_listed.main(args + ["--dry-run"]) == 0 and not out.exists() and not extra.exists()
    assert sync_listed.main(args) == 0
    first = (out.read_bytes(), extra.read_bytes())
    capsys.readouterr()
    assert sync_listed.main(args) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (out.read_bytes(), extra.read_bytes()) == first and report["written"] == {"out": False, "extra_out": False}
    assert report["added"] == [] and report["removed"] == [] and report["requests"] == 0


def test_the_real_builtin_lists_are_all_kept(monkeypatch):
    """原来写死的 183 家和 35 个代码，给齐类别就一家不少。"""
    hk, us = sync_listed.builtin_lists()
    cats = {"HKEX": {c["code"]: "药企" for c in hk}, "US": {t: "药企" for t in us}}
    formal, _, _ = sync_listed.build({"version": "v", "orgs": [], "builtin_categories": cats}, hk, us, None)
    assert len(formal["hkex"]) == 183 and len(formal["sec"]) == 35 and formal["pending_stock_id"] == []
    assert {c["code"] for c in hk} == {c["code"] for c in formal["hkex"]}


def test_unreviewed_categories_carry_the_note_into_the_list_and_reviewed_ones_do_not():
    data = atlas(row(name_cn="恒瑞A", exchange="SSE", code="600276", category_note="按名称初分，未核"),
                 row(name_cn="某", exchange="SZSE", code="002422"), row(name_cn="恒瑞", code="01276", hkex_stock_id=7))
    data["builtin_category_unreviewed"] = {"HKEX": ["00241", "00013"], "US": ["ONC"]}
    formal, _, report = sync_listed.build(data, BUILTIN_HK, BUILTIN_US, None)
    noted = {c["code"] for c in formal["hkex"] if c.get("category_note")}
    assert noted == {"00241", "00013"}                         # 06618、86618 复核过；01276 的行没写标注
    assert {c["ticker"] for c in formal["sec"] if c.get("category_note")} == {"ONC"}
    assert {c["code"] for c in formal["cninfo"] if c.get("category_note")} == {"600276"}
    assert report["category_unreviewed"] == 4
