-- M55 家底页的每日快照：一个入口一行（条数、状态、最早最晚日期、一条记录的键路径），加每个入口最新至多 20 条样例。
-- 页面只读这两张小表，不现查版本大表。数字取自 fetch/coverage.py · table()（M35 对账），这里不另数。
-- source_seq：快照时这个来源最大的发布序号，跟着采集走的轻数（fetch/inventory_live.py）从它往后数新入库的。
-- 每天（采集结束后）由 ops/inventory.py snapshot 整份重写；清库（ops/wipe.py）会把它们一起清掉。
CREATE TABLE IF NOT EXISTS fabric_inventory_watch (
  watch_id text PRIMARY KEY,
  source_id text NOT NULL,
  tier text,
  scheduled boolean NOT NULL,
  plates_version text,
  state text,
  verdict text NOT NULL,
  stored integer NOT NULL,
  site_total integer,
  gap integer,
  earliest_date text,
  latest_date text,
  last_success_at timestamptz,
  bottom_reached_at timestamptz,
  record_keys jsonb NOT NULL DEFAULT '[]'::jsonb,
  source_seq bigint,
  snapshot_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS fabric_inventory_sample (
  watch_id text NOT NULL,
  rank smallint NOT NULL,
  version_id char(64) NOT NULL,
  title text NOT NULL,
  dated text,
  url text,
  body_head text NOT NULL DEFAULT '',
  attachments jsonb NOT NULL DEFAULT '[]'::jsonb,
  PRIMARY KEY (watch_id, rank)
);
