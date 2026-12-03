"""T1-01 12-02 18:46 送库抽检补的联系人规则：“+ 空格 国家码”和“电话”后不带区号的号码、带公告头的附件按所属来源去值、
补洗覆盖带公告头的附件、送库一侧的兜底（名单内来源的正文还带邮箱电话就不入队、上传前停住）。不连库；号码都是编的。"""

from contextlib import contextmanager

import pytest

from clean import clean_stage
from clean import clean_text as ct
from ops import reclean_source
from store import index_publication as ip


def seg_text(out, seg):
    return out["text"][seg["start"]:seg["end"]]


COVER = (
    "# Annual report\n\n"
    "Name, Telephone, E-mail and/or Facsimile number of company contact person\n\n"
    "Chief financial officer\n\n"
    "Tel: + 45 1234 5678\n\n"
    "Telephone: + 44 20 0000 0000\n\n"
    "Net sales grew + 1.23456 percent; margin + 12.5%; shares 1,234,567; period 2024-01-15.\n"
)


@pytest.mark.parametrize("source", ["sec_filings", "sec_8k"])
def test_plus_with_a_space_before_the_country_code_is_removed(source):
    out = ct.clean_markdown(COVER, source_id=source)
    for value in ("+ 45 1234 5678", "+ 44 20 0000 0000", "1234 5678", "20 0000 0000"):
        assert value not in out["text"], value
    for kept in ("Chief financial officer", "+ 1.23456 percent", "+ 12.5%", "1,234,567", "2024-01-15"):
        assert kept in out["text"], kept
    for seg in out["segments"]:  # 每段仍是原文里的连续区间
        src = seg["source"]
        assert ct.normalize_whitespace(COVER[src["start"]:src["end"]]) == seg_text(out, seg)


@pytest.mark.parametrize("line", [
    "Net sales grew + 1.23456 percent.",
    "Change + 12.5% year on year; + 3 sites.",
    "电话会议于 2024 年召开，共 12345678 元。",
    "批准文号 国药准字H12345678，注册证号 20123456。",
])
def test_new_shapes_leave_ordinary_numbers(line):
    assert ct._CONTACT_VALUE.search(line) is None, line


def test_local_number_right_after_the_phone_label_is_removed():
    page = "请与整理组联系。电话：12345678（工作日）；或者联系技术支持电话12345678。\n"
    out = ct.clean_markdown(page, source_id="phirda_policy")
    assert "12345678" not in out["text"] and "工作日" in out["text"] and "技术支持" in out["text"]


@pytest.mark.parametrize("source,line,value", [
    ("cde", "如有疑问请及时致电咨询，咨询电话：（010）00000000－123。", "00000000"),
    ("cde", "联系电话：00000000-123。", "00000000"),
    ("cde", "联系电话： 00000000、00001。", "00000000"),
    ("nmpa", "监督电话：（0000）0000000、00000", "0000000"),
    ("nmpa", "监督电话： 0571- 00000000", "00000000"),
    ("nmpa", "监督电话：123-45678", "45678"),
    ("sec_8k", "Stockholm Sweden Tel: +46 (0)8 000 0000 ADR Depositary", "000 0000"),
    ("sec_8k", "Tel: +46 (0) 8 000 0000 A copy", "000 0000"),
])
def test_more_shapes_from_the_queue(source, line, value):
    out = ct.clean_markdown("# T\n\n" + line + "\n", source_id=source)
    assert value not in out["text"], (line, out["text"])
    assert "－123" not in out["text"] and "-123" not in out["text"]  # 分机号跟着去


@pytest.mark.parametrize("source,line,value,kept", [
    ("cde", "联系人某某，联系电话00000000---123。我中心", "00000000", "联系电话"),
    ("cde", "第一分会场：电话：00000000- 123；邮箱：", "00000000", "第一分会场"),
    ("cde", "请通过邮件或电话（00000000、0000）方式联系", "00000000", "方式联系"),
    ("cde", "每日下午以后），电话：00000000-协培组。", "00000000", "协培组"),
    ("cde", "联 系 人： 某某 Tel：010--00000000", "00000000", "Tel："),
    ("cde", "联系人：某某/电话： 0000-0000/邮箱：", "0000-0000", "邮箱"),
    ("cde", "或拨打客服电话：400-0000-000寻求帮助。", "0000-000", "寻求帮助"),
    ("cde", "邮编号：100000 电话：+86 (10) 000 0000- http", "000 0000", "邮编号"),
    ("sec_filings", "Basel, Switzerland Tel.: + 41 - 61 - 000-0000 Fax: + 41 - 61 - 000-0001", "000-000", "Tel.:"),
    ("sec_filings", "(Registrant's telephone number, including area code): +44 20 0000 0000", "0000 0000", "area code"),
    ("pubmed", "Correspondence: author.one@example.invalid; Tel: +1 000 000 0000", "author.one@", "Correspondence"),
])
def test_labelled_numbers_go_and_the_label_stays(source, line, value, kept):
    out = ct.clean_markdown("# T\n\n" + line + "\n", source_id=source)
    assert value not in out["text"], (line, out["text"])
    assert kept in out["text"], (line, out["text"])


def test_table_rows_keep_the_label_and_lose_the_number():
    out = ct.clean_markdown("| 单位 | 联系方式 |\n| --- | --- |\n| 某中心 | 电话：010-00000000 |\n", source_id="nmpa")
    assert "| 某中心 | 电话： |" in out["text"]


@pytest.mark.parametrize("line", [
    "Tel Aviv University and the Hotel 2024 study enrolled 1,234,567 people.",
    "Phone 3 cohort; telephone interviews in 2019-2020.",
    "电话会议于 2024 年召开。",
    "（2024）年度报告，第 12345678 号。",
    "| 001 | 肌苷片 | 某药业有限公司 | 12000000000-01 |",  # 生产批号：11 位数后接“-01”，不是手机
])
def test_label_and_bracket_rules_leave_other_numbers(line):
    assert ct._CONTACT_VALUE.search(line) is None, line


PLACEHOLDER_MOBILE = "138" + "0" * 8  # 公开占位号；拼接写，推送前扫描不把它当真号


@pytest.mark.parametrize("source,value", [
    ("medrxiv", "author.one@example.invalid"), ("biorxiv", "author.one@example.invalid"),
    ("phirda_industry", PLACEHOLDER_MOBILE), ("phirda_rd", PLACEHOLDER_MOBILE)])
def test_newly_listed_sources(source, value):
    page = "# Title\n\nCorrespondence: Author One, %s\n\nResults were consistent across 12 sites.\n" % value
    out = ct.clean_markdown(page, source_id=source)
    assert value not in out["text"] and "Author One" in out["text"] and "12 sites" in out["text"]


ATTACHMENT = ("| 序号 | 单位 | 咨询电话 |\n| --- | --- | --- |\n| 1 | 某中心 | 010-00000000 |\n\n"
              "咨询电话：010-00000000，监督电话：010-00000001，咨询邮箱：jobs@example.invalid。\n\n"
              "填写人 某某 联系电话 0571-0000000 电子邮箱 someone@example.invalid\n")


@pytest.mark.parametrize("source", ["cde", "nmpa"])
def test_attachments_with_a_parent_header_lose_contact_values(source):
    facts = {"role": "attachment", "parent_title": "某公告", "parent_publish_date": "2026-01-01"}
    inp = {"title": "附件1.xlsx", "facts": facts, "text": ATTACHMENT, "method": "office_xlsx", "attempts": []}
    out = clean_stage._clean_by_basis(source, inp, "attachment_with_parent")
    for value in ("010-00000000", "010-00000001", "0571-0000000", "jobs@example.invalid", "someone@example.invalid"):
        assert value not in out["text"], value
    assert out["text"].startswith("# ") and "某中心" in out["text"] and "监督电话" in out["text"]
    assert "excluded_by_rule:" + ct.CONTACT_RULE in out["warnings"]


def test_contact_source_does_not_bring_in_site_templates():
    page = "首页 > 通知公告\n\n正文一段，咨询电话：010-00000000。\n"
    plain = ct.clean_markdown(page)
    only_contacts = ct.clean_markdown(page, contact_source="nmpa")
    assert "010-00000000" in plain["text"] and "010-00000000" not in only_contacts["text"]
    assert only_contacts["text"].split("010")[0] == plain["text"].split("010")[0]


def test_has_contact_value_follows_the_cleaning_rule():
    assert ct.has_contact_value("phirda_policy", ATTACHMENT)  # 不经清洗的附件正文
    assert not ct.has_contact_value("arxiv", ATTACHMENT)  # 名单外的来源不管
    assert not ct.has_contact_value("cde", ct.clean_markdown(ATTACHMENT, contact_source="cde")["text"])
    assert not ct.has_contact_value("sec_filings", ct.clean_markdown(COVER, source_id="sec_filings")["text"])
    assert not ct.has_contact_value("cde", "")


# ---- 结构化清洗：召回记录、临床登记（项目经理定：规矩不分来源） -------------------------------------------------

RECALL = (
    "# Drug X 10 mg vials, Some Pharmacy, Some City, TX 00000, Tel: 000-000-0001\n\n"
    "**product_description**: Drug X 10 mg vials, Compounded by Some Pharmacy, 1 Main St, Some City, TX 00000, "
    "(000) 000-0000, Email: pharmacy@example.invalid\n"
    "**code_info**: Exp Date: 1/1/26; Lot#: 012-12345678, Exp 2026\n"
    "**openfda**: {\"spl_id\": [\"12345678-1234-4ed1-a123-1234567890ab\"]}\n"
    "**recalling_firm**: Some Pharmacy\n"
)


def test_recall_records_lose_firm_phone_and_email_but_keep_lot_numbers():
    out = ct.clean_markdown(RECALL, source_id="fda_api_enforcement")
    for gone in ("(000) 000-0000", "pharmacy@example.invalid", "000-000-0001"):  # 标题行里的也去
        assert gone not in out["text"], gone
    for kept in ("Some Pharmacy", "TX 00000", "Email:", "Lot#: 012-12345678", "a123-1234567890ab"):
        assert kept in out["text"], kept
    assert "excluded_by_rule:" + ct.CONTACT_RULE in out["warnings"]
    assert not ct.has_contact_value("fda_api_enforcement", out["text"])  # 批号、编号那几节送库兜底也不看
    assert ct.has_contact_value("fda_api_enforcement", ct.clean_field_record(RECALL)["text"])  # 不去值时会被挡
    # 名单外的接口记录（说明书）照旧不动
    assert "(000) 000-0000" in ct.clean_markdown(RECALL, source_id="fda_api_drug_label")["text"]


def test_registry_loses_contacts_in_text_and_site_contact_names():
    facts = {"trial_id": "NCT00000000", "organization_study_id": "123-456-7890",
             "eligibility": "Inclusion: adults. Questions: Call Center 1-800-000-0000, email trials@example.invalid",
             "lead_sponsor": "Some Pharma Inc",
             "locations": [{"facility": "Site A", "country": "Thailand",
                            "contacts": [{"name": "Dr Lead", "role": "PRINCIPAL_INVESTIGATOR"}]}]}
    out = ct.clean_registry(facts, {}, summary="Contact: Study Desk; +66 0 000 0000; desk@example.invalid", title="T")
    text_ = out["text"]
    for gone in ("1-800-000-0000", "trials@example.invalid", "+66 0 000 0000", "desk@example.invalid", "Dr Lead"):
        assert gone not in text_, gone
    for kept in ("NCT00000000", "123-456-7890", "Some Pharma Inc", "Call Center", "Study Desk",
                 "PRINCIPAL_INVESTIGATOR"):
        assert kept in text_, kept
    assert out["warnings"] == ["excluded_by_rule:" + ct.CONTACT_RULE]
    assert not ct.has_contact_value("clinicaltrials", text_)


def test_reclean_can_stay_with_indexed_versions(monkeypatch):
    monkeypatch.delenv("FABRIC_DB", raising=False)
    assert ":only_indexed" in reclean_source._CANDIDATES and "index_publications" in reclean_source._CANDIDATES
    with pytest.raises(SystemExit):
        reclean_source.main(["clinicaltrials", "--before", "2026-12-03", "--only-indexed", "--apply"])


# ---- 送库一侧兜底-----------------------------------------------------------------------------------------------

class Stop(Exception):
    pass


class Conn:
    def __init__(self, key):
        self.key = key

    def execute(self, statement, params=None):
        if "FROM index_targets WHERE enabled" in str(statement):
            return [(self.key,)]
        raise Stop(str(statement)[:40])


TARGET = ip.IndexTarget(source_instance="i", source_id="phirda_policy", is_demo=False, knowledge_base_id="kb",
                        source_scope="cn_policy")


def test_enqueue_skips_bodies_that_still_carry_contacts(monkeypatch):
    class Mappings(list):
        def mappings(self):
            return self

    payloads = [{"version_id": "att1"}, {"version_id": "web1"}]
    records = {"att1": "phirda_policy", "web1": "phirda_policy"}

    class Record:
        def __init__(self, payload):
            self.version_id = payload["version_id"]
            self.source_id = records[self.version_id]
            self.source_record_id = "r-" + self.version_id
            self.is_demo = False
            self.facts = {"role": "attachment"}

    class Versions(Conn):
        def execute(self, statement, params=None):
            if "FROM fabric_versions" in str(statement):
                return Mappings({"payload": p, "proof_available_at": None} for p in payloads)
            return super().execute(statement, params)

    monkeypatch.setattr(ip, "current_artifacts", lambda conn, ids: {
        "att1": {"body": ATTACHMENT}, "web1": {"body": "政策正文，没有联系方式。"}})
    monkeypatch.setattr(ip, "pdf_versions", lambda conn, ids: set())
    monkeypatch.setattr(ip, "_identifiers", lambda conn, arts: {})
    monkeypatch.setattr(ip.VersionRecord, "model_validate", staticmethod(Record))
    monkeypatch.setattr(ip, "_admitted", lambda *a, **k: True)
    monkeypatch.setattr(ip, "metadata", lambda record, *a: record.version_id)
    monkeypatch.setattr(ip.index_pieces, "plan", lambda body, segs: [])
    queued = []
    monkeypatch.setattr(ip, "_enqueue", lambda conn, target, record, *a: queued.append(record.version_id) or 1)
    assert ip.enqueue_versions(Versions(TARGET.key()), ["att1", "web1"], configured=[TARGET]) == 1
    assert queued == ["web1"]


def test_a_queued_entry_with_contacts_is_stopped_before_upload(monkeypatch):
    class Client:
        def status(self, pid):
            raise AssertionError("must not contact the bridge")

        def publish(self, body):
            raise AssertionError("must not upload")

    @contextmanager
    def begin():
        yield object()

    class Engine:
        def begin(self):
            return begin()

    monkeypatch.setattr(ip.records, "fabric_engine", lambda: Engine())
    monkeypatch.setattr(ip, "pdf_versions", lambda conn, ids: set())
    monkeypatch.setattr(ip, "_artifact_text", lambda conn, v, k: ATTACHMENT)
    row = {"version_id": "att1", "artifact_key": "k", "piece": None, "remote_id": "p", "id": "j",
           "config": {"source_id": "phirda_policy"}}
    out = ip._publish(row, Client())
    assert out["state"] == "blocked" and out["error"]["code"] == "index_contact_held"


class Versions:
    def execute(self, statement, params=None):
        return [("att1",)]


@pytest.mark.parametrize("sent,expected", [(True, "revoked"), (False, "active")])
def test_a_sent_current_body_with_contacts_is_withdrawn(monkeypatch, sent, expected):
    @contextmanager
    def begin():
        yield Versions()

    class Engine:
        def begin(self):
            return begin()

    monkeypatch.setattr(ip.records, "fabric_engine", lambda: Engine())
    monkeypatch.setattr(ip, "_readable", lambda conn, source: True)
    monkeypatch.setattr(ip, "current_artifacts", lambda conn, ids: {
        "att1": {"body": ATTACHMENT, "processor_version": "p", "text_sha256": "s", "segments": []}})
    monkeypatch.setattr(ip.index_pieces, "keys", lambda body, segs: [None])
    row = {"config": {"source_id": "phirda_policy", "is_demo": False}, "enabled": True, "source_record_id": "r",
           "artifact_key": "p:s", "piece_key": None, "state": "ready" if sent else "queued",
           "first_send_at": "2026-12-02" if sent else None, "knowledge_id": "k" if sent else None, "receipt": None}
    assert ip._wanted(row) == expected  # 没发出过的照常往下走，到上传前停成 blocked（上一条测试）


def test_an_old_sent_body_with_contacts_is_withdrawn_without_waiting_for_its_replacement(monkeypatch):
    @contextmanager
    def begin():
        yield Versions()

    class Engine:
        def begin(self):
            return begin()

    monkeypatch.setattr(ip.records, "fabric_engine", lambda: Engine())
    monkeypatch.setattr(ip, "_readable", lambda conn, source: True)
    # 补洗后当前产物是新正文（没有联系人，还没 ready）；条目发出去的是旧正文
    monkeypatch.setattr(ip, "current_artifacts", lambda conn, ids: {
        "att1": {"body": "新正文", "processor_version": "p", "text_sha256": "new", "segments": []}})
    monkeypatch.setattr(ip, "artifact_ready", lambda *a: False)
    row = {"config": {"source_id": "sec_filings", "is_demo": False}, "enabled": True, "source_record_id": "r",
           "version_id": "att1", "artifact_key": "p:old", "piece_key": None, "state": "ready",
           "first_send_at": "2026-12-02", "knowledge_id": "k", "receipt": None, "target_id": "t"}
    monkeypatch.setattr(ip, "_artifact_text", lambda conn, v, k: "Tel: + 45 1234 5678" if k == "p:old" else "")
    assert ip._wanted(row) == "revoked"
    monkeypatch.setattr(ip, "_artifact_text", lambda conn, v, k: "no contacts here")
    assert ip._wanted(row) == "retiring"  # 不带联系人的旧正文照旧先上后下


# ---- 补洗覆盖带公告头的附件-------------------------------------------------------------------------------------

def test_reclean_input_covers_attachments_with_a_parent_header():
    facts = {"role": "attachment", "parent_title": "某公告"}
    final = {"status": "parsed", "text": ATTACHMENT, "parse_method": "office_xlsx", "parse_attempts": []}
    row = {"source_id": "cde", "facts": facts, "title": "附件1.xlsx"}
    inp, basis = reclean_source._input(row, final)
    assert basis == "attachment_with_parent" and inp["text"] == ATTACHMENT and inp["method"] == "office_xlsx"
    assert reclean_source._input({**row, "source_id": "phirda_policy"}, final) is None  # 不带公告头：不经清洗
    assert reclean_source._input(row, None) is None
    assert reclean_source._input(row, {**final, "status": "failed"}) is None
    out = clean_stage._clean_by_basis("cde", inp, basis)
    assert reclean_source.contact_values("cde", ATTACHMENT) == (1, 1)
    assert reclean_source.contact_values("cde", out["text"]) == (0, 0)
