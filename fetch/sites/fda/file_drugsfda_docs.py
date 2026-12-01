"""Drugs@FDA 整份文件（M62）：取每个工作日更新的 drugsatfda.zip（约 6 MB，12 张表，制表符分隔），一个申请号一条，
带批准函等文件的网址（ApplicationDocs）、每次提交（Submissions）和产品（Products）。接口版没有文件网址，这份补它。
入口页 https://www.fda.gov/drugs/drug-approvals-and-databases/drugsfda-data-files ；官方说明是公有领域资料（openFDA 条款 CC0）。"""
from fetch.api_fields import record
from fetch.extractors.bulk_file import fetch_bytes, group_by, need_columns, read_zip_tables

SITE_KEY = "fda_drugsfda_files"
URL = "https://www.fda.gov/media/89850/download?attachment"
PAGE = "https://www.accessdata.fda.gov/scripts/cder/daf/index.cfm?event=overview.process&ApplNo={}"
LABEL = "Drugs@FDA"


def build_records(tables: dict):
    apps = tables.get("applications", [])
    need_columns(apps, ("ApplNo", "ApplType", "SponsorName"), LABEL)
    docs, subs, prods = (tables.get(n, []) for n in ("applicationdocs", "submissions", "products"))
    need_columns(docs, ("ApplNo", "ApplicationDocsURL"), LABEL)
    doc_types = {row.get("ApplicationDocsType_Lookup_ID"): row.get("ApplicationDocsType_Lookup_Description", "")
                 for row in tables.get("applicationsdocstype_lookup", [])}
    docs_by, subs_by, prods_by = (group_by(rows, lambda row: row["ApplNo"]) for rows in (docs, subs, prods))
    for app in sorted(apps, key=lambda row: row["ApplNo"]):  # 按申请号排稳，分段读才接得上
        number = app["ApplNo"]
        documents = [{"type": doc_types.get(d.get("ApplicationDocsTypeID"), ""), "submission_type": d.get("SubmissionType", ""),
                      "submission_no": d.get("SubmissionNo", ""), "title": d.get("ApplicationDocsTitle", ""),
                      "url": d.get("ApplicationDocsURL", ""), "date": d.get("ApplicationDocsDate", "")}
                     for d in docs_by.get(number, [])]
        names = [p.get("DrugName", "") for p in prods_by.get(number, []) if p.get("DrugName")]
        title = f"{app['ApplType']}{number} {names[0] if names else ''} {app['SponsorName']}".strip()
        lines = [f"# {title}", "", f"**ApplNo**: {number}", f"**ApplType**: {app['ApplType']}",
                 f"**SponsorName**: {app['SponsorName']}", f"**ApplPublicNotes**: {app.get('ApplPublicNotes', '')}"]
        lines += [f"**product**: {p}" for p in prods_by.get(number, [])]
        lines += [f"**submission**: {s}" for s in subs_by.get(number, [])]
        lines += [f"**document**: {d}" for d in documents]
        dates = [d["date"] for d in documents if d["date"]] or [x.get("SubmissionStatusDate", "") for x in subs_by.get(number, []) if x.get("SubmissionStatusDate")]  # 没有文件的用最近一次提交状态日期
        yield record(SITE_KEY, number, title, max(dates) if dates else "", "\n".join(lines), PAGE.format(number),
                     category="药品批准文件", summary=", ".join(names[:3]),
                     extra={"appl_no": number, "appl_type": app["ApplType"], "sponsor": app["SponsorName"],
                            "documents": documents, "document_count": len(documents),
                            "submissions": subs_by.get(number, []), "products": prods_by.get(number, []),
                            "file": URL})


def iter_drugsfda_docs(api):
    yield from build_records(read_zip_tables(fetch_bytes(api["url"], LABEL), "\t", LABEL))


CONFIG = {
    "name": "FDA Drugs@FDA 整份文件（批准函网址）",
    "source_type": "api",
    "url_pattern": "fda.gov/media/89850",
    "api": {"url": URL},
    "api_fetcher": iter_drugsfda_docs,
}
