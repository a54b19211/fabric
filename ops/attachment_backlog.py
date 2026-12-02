"""只读：附件转文字存量，分口径计数（12-02）。

“待解析”拆成两个数：核心附件（港交所以外的来源 + 港交所 1–3 档：年报中报、内幕消息等、业绩和交易公告）真正要解的，
和港交所程序性公告（翌日披露报表、月报表、通函、其他不在 HKEX_TIERS 里的类别；永不解析、继续跳过）。
每一类按当前处理器版本下最新一次结果的状态分：parsed、incomplete、unsupported、failed（还会重试 / 次数用完）、pending（没做过）；
失败原因单列云端超页（cloud_too_many_pages，云端做不了，归自部署 MinerU）和云端超时。

  scripts/fabric.sh run -m ops.attachment_backlog
"""

import sys

SQL = """
WITH att AS (
  SELECT v.version_id, v.source_id,
         (SELECT p.payload->'facts'->'structured'->>'summary' FROM fabric_attachment_links l
            JOIN fabric_versions p ON p.version_id=l.parent_version_id
            WHERE l.attachment_version_id=v.version_id LIMIT 1) AS summ
  FROM fabric_versions v
  WHERE v.source_id = ANY(:sources) AND v.payload->'facts'->>'role'='attachment'
), last AS (
  SELECT DISTINCT ON (d.version_id) d.version_id, d.status, d.attempt, d.parse_attempts::text AS pa
  FROM derived_clean_text d WHERE d.processor_version=:pv ORDER BY d.version_id, d.attempt DESC
)
SELECT CASE
     WHEN a.source_id NOT IN ('hkex','hkex_reports') THEN '其他来源'
     WHEN a.summ ~ :never THEN '港交所程序性'
     WHEN a.summ ~ :t0 THEN '港交所第1档'
     WHEN a.summ ~ :t1 THEN '港交所第2档'
     WHEN a.summ ~ :t2 THEN '港交所第3档'
     ELSE '港交所程序性' END AS kind,
  CASE WHEN l.status IS NULL THEN 'pending'
       WHEN l.status='failed' AND l.attempt>=:max_attempts THEN 'failed_dead'
       WHEN l.status='failed' THEN 'failed_retry' ELSE l.status END AS state,
  CASE WHEN l.status='failed' AND l.pa LIKE '%cloud_too_many_pages%' THEN '云端超页'
       WHEN l.status='failed' AND l.pa LIKE '%cloud_timeout%' THEN '云端超时' ELSE '' END AS why,
  count(*)
FROM att a LEFT JOIN last l USING (version_id)
GROUP BY 1,2,3 ORDER BY 1,2,3
"""


def counts():
    import re

    from sqlalchemy import text

    from clean import attachment_parse
    from clean import derived_text as dt
    from store.records import fabric_engine

    params = {"sources": list(dt.ATTACHMENT_SOURCES), "pv": attachment_parse.PROCESSOR_VERSION,
              "never": "^(" + "|".join(re.escape(n) for n in dt.HKEX_NEVER) + ")", "max_attempts": dt.MAX_ATTEMPTS,
              **{f"t{i}": dt.hkex_tier_pattern(i) for i in range(len(dt.HKEX_TIERS))}}
    with fabric_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        return [tuple(r) for r in conn.execute(text(SQL), params).all()]


def main():
    try:
        rows = counts()
    except Exception as exc:  # noqa: BLE001 -- 只打印异常类名（连库报错里可能有连接串）
        print("读不到：" + type(exc).__name__, file=sys.stderr)
        return 1
    todo = {"pending", "failed_retry", "failed_dead"}
    core = sum(n for k, s, _, n in rows if k != "港交所程序性" and s in todo)
    noise = sum(n for k, s, _, n in rows if k == "港交所程序性" and s in todo)
    print(f"核心附件待解（含失败）：{core}；港交所程序性公告（永不解析，跳过）：{noise}")
    for kind, state, why, n in rows:
        print("\t".join((kind, state, why, str(n))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
