-- M44 每天一行对账快照：对账表（fetch/coverage.py · table()）每天落一份，一个入口一天一行，同一天重跑覆盖（先删这一天再写）。
-- day 是北京日。reading_during_snapshot：落快照时这个入口的采集还在读（推到 07:00 还没读完，照落并标出来）。
-- 只加不改：新表，不动已有的表和数据。清库（ops/wipe.py）会一起清掉（它清除"来源开关表、迁移账本"等保留表以外的全部表）。
CREATE TABLE IF NOT EXISTS fabric_coverage_daily (
  day date NOT NULL,
  watch_id text NOT NULL,
  tier text,
  state text,
  site_total integer,
  stored integer NOT NULL,
  gap integer,
  verdict text NOT NULL,
  last_success_at timestamptz,
  reading_during_snapshot boolean NOT NULL DEFAULT false,
  snapshot_at timestamptz NOT NULL,
  PRIMARY KEY (day, watch_id)
);
