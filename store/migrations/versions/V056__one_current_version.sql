-- 一条记录（来源、是否演示、记录号）任何时刻只有一个现行版本（replaced_by 为空）。
-- 以前来源自己的版本和旧库迁入的版本各算各的现版，同一记录号可以有两个现行版本，规则上挡不住（设计稿 F2）。
-- 先把已有的重复现版收拢：每条记录留一个现版——来源自己的优先，同身份取发布序号最大的；
-- 其余的 replaced_by 指向留下的那个（只补 replaced_by，原件不动，append-only 触发器允许补一次）。
-- 然后加唯一索引兜底：写入时再出现第二个现版，整次写入回滚。
WITH ranked AS (
  SELECT version_id, source_id, is_demo, source_record_id,
         first_value(version_id) OVER w AS keep_id,
         row_number() OVER w AS rn
  FROM fabric_versions
  WHERE replaced_by IS NULL
  WINDOW w AS (PARTITION BY source_id, is_demo, source_record_id
               ORDER BY (COALESCE(payload->'facts'->>'publication_role','source_record') = 'source_record') DESC,
                        published_seq DESC)
)
UPDATE fabric_versions v SET replaced_by = r.keep_id
FROM ranked r
WHERE v.version_id = r.version_id AND r.rn > 1;

DROP INDEX IF EXISTS fabric_versions_current;
DROP INDEX IF EXISTS history_versions_current;
CREATE UNIQUE INDEX fabric_versions_current ON fabric_versions (source_id, is_demo, source_record_id)
  WHERE replaced_by IS NULL;
