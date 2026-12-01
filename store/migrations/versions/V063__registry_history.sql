-- M65 登记库试验的历史版本：取自 AACT（CTTI）按月归档，只存雷达盯的几项（状态、主要完成日期、入组人数、分期、牵头申办方）。
-- 单独一张表，不进 fabric_versions：不占 published_seq，不进版本读取和差别，不进清洗和索引，所以不会被监测或 S1 当成新变化。
-- 每个试验每个归档月份最多一行；同一试验相邻两个归档月份这几项没变就不再存。按月归档，变化发生在某月到某月之间。
-- 出处：snapshot_id、snapshot_created_at、archive_file、archive_size_bytes 原样记下归档文件的来历。来自 AACT（CTTI），数据源自 ClinicalTrials.gov。
-- 只加不改：新表，不动已有的表和数据。清库（ops/wipe.py）保留它（它不是采集结果，重取要下很大的归档）。
CREATE TABLE IF NOT EXISTS fabric_registry_history (
  nct_id text NOT NULL,
  archive_month text NOT NULL CHECK (archive_month ~ '^[0-9]{4}-[0-9]{2}$'),
  status text,
  primary_completion_date text,
  enrollment integer,
  phase text[] NOT NULL DEFAULT '{}',
  lead_sponsor text,
  snapshot_id integer NOT NULL,
  snapshot_created_at timestamptz NOT NULL,
  archive_file text NOT NULL,
  archive_size_bytes bigint,
  origin text NOT NULL DEFAULT 'aact_monthly_archive',
  imported_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (nct_id, archive_month)
);
CREATE INDEX IF NOT EXISTS fabric_registry_history_month ON fabric_registry_history (archive_month);
