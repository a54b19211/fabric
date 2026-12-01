"""家底页小窗读记录：外层只放开标题 title 这一个键（药监公告、协会新闻等栏目的标题存在记录外层，facts 里没有）。不连库。"""

import pytest

from fetch import inventory_rows
from store.record_models import FabricError


def test_title_is_a_readable_path_and_nothing_else_of_the_record_outside_facts_is():
    for ok in ("title", "facts.title", "source_url", "first_seen_at", "source_updated_at"):
        assert inventory_rows.PATH.match(ok)
    for bad in ("clean_text", "raw_content", "payload", "facts", "title.x", "title[0]", "Title", "titles", "parser_version"):
        assert not inventory_rows.PATH.match(bad), bad


def test_the_page_and_value_readers_accept_title_and_still_refuse_other_outer_keys():
    with pytest.raises(FabricError) as refused:
        inventory_rows.page(["ct-drug-trials"], ["title", "clean_text"])
    assert refused.value.code == "bad_path"
    with pytest.raises(FabricError):
        inventory_rows.value("0" * 64, "clean_text")
