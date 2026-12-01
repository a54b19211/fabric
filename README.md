# Fabric：抓、洗、存公开原件

## 这是什么

Fabric 是 BioRadar 里管“公开原件”的那一层：把监管公告、临床登记、文献、企业披露、新闻等公开资料从各来源**抓**下来，
**洗**成干净正文、编号、画像和质量分，按版本只追加地**存**进资料库，并把清洗正文送进知识库 WeKnora。
雷达和图谱（Atlas）只经 HTTP 接口（`api/`）读这里的结果，不直接碰库；图谱的抽取、消歧、审核不在本仓。

## 怎么跑

环境：CPython 3.12、uv 0.13.0；`make venv` 只按 `requirements.lock` 装。服务器上的部署检出是 `/data/projects/fabric`，用它的 `.venv`。

常驻服务（`ops/systemd/*.service`，装到 `~/.config/systemd/user/`，`systemctl --user start|restart <名>`）：

| 服务 | 启动的程序 | 做什么 |
|---|---|---|
| datafabric-scheduler | `python -m run.scheduler` | 到点给各来源建采集任务，放进 Redis 队列 |
| datafabric-fetch-worker | `rq worker … extraction` | 执行采集任务（`fetch/fetch_job.py`），原件存成版本 |
| datafabric-clean | `python -m run.clean --loop` | 新版本的正文、编号、画像、登记差分，再给画像过的版本打质量分 |
| datafabric-index | `python -m run.index` | 清洗正文送进 WeKnora |
| datafabric-api | `uvicorn api.main:app` | HTTP 接口（前缀 `/api/fabric`） |
| datafabric-weknora | `uvicorn weknora.app:app_factory` | WeKnora 桥接服务（回环 18564，单副本） |

定时器：`datafabric-coverage.timer`（每天 06:05，按入口对账快照）、`datafabric-inventory.timer`（每天 06:10，库存快照）。
附件正文解析 `python -m run.attachments --loop` 没有服务文件，要用时手动起。

命令一律经 wrapper，用服务的那份环境，不受登录终端代理影响：

```bash
scripts/fabric.sh run ops/check_sources.py            # 在 .venv 里执行脚本；或 run -m 模块
scripts/fabric.sh check-db [--reset]                  # 隔离库 fabric_check：没有就建，迁移跑到最新
FABRIC_DB=fabric_check scripts/fabric.sh run main_etl.py --source nmpa --max 5   # 调试一个来源（会写库）
```

`FABRIC_DB` 只许 `fabric` 或 `fabric_check`；会写库的命令（如 `ops/recollect.py`）必须显式给，调试一律用 `fabric_check`。
来源开关在库里：`fabric_sources.read_enabled`（能不能读）、`fetch_enabled`（定时刷新抓不抓），管理员用
`GET/PATCH /api/fabric/admin/sources` 看和改，改动记进 `fabric_source_switch_log`。定时抓 = 目录里有计划 + 两个开关都开。

## 配置在哪

- 文件：`~/.config/datafabric-publication/runtime.env`（服务的 `EnvironmentFile`，权限 600，不进 Git）；样例 `.env.example`；WeKnora 桥接另有私有 `runtime.json`（路径由 `WEKNORA_KDD_CONFIG` 指）。
- 必需键：`DATAFABRIC_DATABASE_URL`（资料库）、`DATAFABRIC_REDIS_URL`（采集队列，定时刷新用）。
- 接口：`DATAFABRIC_READ_TOKEN`、`DATAFABRIC_ADMIN_TOKEN`。知识库：`WEKNORA_KDD_URL`、`WEKNORA_KDD_TOKEN`、`DATAFABRIC_INDEX_TARGETS`（JSON 数组，一项 = 一个来源进哪个知识库，最多 32 项）。
- 可选：`DATAFABRIC_PROXY_NCCN`（只有站点配置写了 `proxy_env` 的站点用）、`DATAFABRIC_FETCH_ENABLED`（false = 这个实例不出网）、`DATAFABRIC_WATCHES`（覆盖刷新计划）、`DATAFABRIC_PUBLICATION_DISK_PATH` 和 `DATAFABRIC_PUBLICATION_MIN_FREE_BYTES`（磁盘余量不足时不建新任务）。
- 其余通用设置（数据根目录、并发、重试）在 `settings.py`。刷新哪些来源、多久一轮写在 `fetch/catalog.py · WATCHES`。

## 数据在哪

- 资料库：PostgreSQL 库 `fabric`（正式）、`fabric_check`（隔离测试库）；主要表 `fabric_versions`（只追加的版本）、`fabric_runs`、`fabric_attachment_links`、`derived_*`（清洗结果）、`index_publications`（送知识库的待办）、`fabric_sources`（来源和开关）。
- 附件原件和抓取落盘文件：数据根目录下的 `raw/`（`settings.py` 的 `DATA_ROOT`），按 sha256 去重。
- 知识库向量在 WeKnora；桥接服务的回执在 SQLite（`weknora/storage.py`）。共用基础设施（PostgreSQL、Redis、WeKnora）在部署仓库。

## 来源怎么加：一个文件 + 目录里一行

1. `fetch/sites/` 加一个文件，写 `SITE_KEY` 和 `CONFIG`。网页站点写列表入口 `start_urls`、选择器、翻页（照 `nmpa.py`；列表上的详情链接是脚本、总数写在分页栏的，再配 `list_urls`、`list_total`，照 `cde_ctr.py`）；接口、RSS 写 `"source_type": "api"` 和读取函数 `api_fetcher`（照 `arxiv.py`、`rss_press.py`；一家公司一组的照 `sec_filings.py`）。
2. 读取函数是生成器，从新到旧每读到一条 `yield fetch.api_fields.record(...)`：
   - `site` 来源编号，`key` 这条记录在来源里不变的编号（DOI、公告号、链接）：记录号 = uuid5(site:key)，同一个 key 再读到是同一条记录，内容变了自动存成新版本；
   - `title`、`publish_date`（来源写的发布日期）、`url`（原文链接）、`category` / `summary`（画像分类用）；
   - `markdown` 正文：`# 标题` 开头，原文有小节的写 `## 小节名`；`extra` 放来源特有字段（进 `facts.extra`）。
   读不到的一条 `yield ItemUnreadable(网址, 原因)`，不要抛异常、不要拿摘要充数；出网只用 `fetch.transport.get`（限速在目录里）。
3. `fetch/catalog.py` 的 `SPECS` 加一行 `_site(...)`（编号、名称、证据类型、限速组和间隔、覆盖说明），要定时抓的在 `WATCHES` 加一行 `_watch(...)`。
4. 跑迁移 runner 给 `fabric_sources` 补来源行：`scripts/fabric.sh run -m store.migrations.runner --db fabric --apply`（`--plan` 只列出没跑的迁移）。然后 `make test`，真抓用 `fabric_check` 跑 `main_etl.py --source <编号> --max 5`。

## 测试怎么跑

- `make test`：单元测试，不连库；`make lint`；`make metrics`（函数 80 行、复杂度 20 的门槛）。
- 全量（含要库的测试）：先 `scripts/fabric.sh check-db` 建好 `fabric_check`，再 `FABRIC_DB=fabric_check scripts/fabric.sh run -m pytest`。
- `make test-integration`：起临时 PostgreSQL/Redis 容器，跑完删掉；`make check-lock` 要连 PyPI（服务器上临时加 `HTTPS_PROXY`）。

## 目录说明

| 目录 | 做什么 |
|---|---|
| `main_etl.py` | 一个来源从抓到存的全过程，从上往下一步一个函数；调试和读代码从这里开始 |
| `fetch/` 抓 | 来源目录 `catalog.py`、读法 `sources.py`、原件投影 `projection.py`、网站读取 `site_crawler.py`、站点配置 `sites/`、详情页提取 `extractors/`、出网 `transport.py`、采集任务 `fetch_job.py`、定时刷新 `source_refresh.py` |
| `clean/` 洗 | 正文 `clean_text.py`、编号 `identifiers.py`、画像 `profile.py`、登记差分 `registry_changes.py`，由 `clean_stage.py` 按版本批量做；附件解析 |
| `store/` 存 | 存版本和读版本 `records.py`、数据形状 `record_models.py`、送知识库 `index_publication.py`、检索 `retrieval.py`、迁移 `migrations/` |
| `api/` 对外 | 雷达读的 HTTP 接口 `api/routers/fabric.py` |
| `run/` 运行 | 常驻程序入口：派活 `scheduler.py`、清洗 `clean.py`、附件 `attachments.py`、索引 `index.py` |
| `weknora/` 桥接 | WeKnora 桥接服务，见文末 |
| `ops/` 运维 | 体检 `check_sources.py`、补抓 `backfill_source.py`、按入口对账 `coverage.py`、库存 `inventory.py`、补指纹 `backfill_fingerprint.py`（规则改了用 `--recompute <来源>`）、补编号 `backfill_identifiers.py`、删重复版本 `dedupe_versions.py`、撤下不该有的记录 `withdraw_records.py`（存墓碑版本，不删历史）、`systemd/` 服务文件、代码门槛 |
| `scripts/` | `fabric.sh` wrapper |

谁调谁：`run/`、`api/` → `fetch/`、`clean/` → `store/`。存（`store/records.py`）不调读取和清洗，只用来源目录、投影和数据形状这些不连库、不联网的东西。

## 交接注意

- 合并代码后必须重启会 import 它的常驻服务（scheduler、fetch-worker、clean、index、api，桥接有改动时加 weknora），再核一条**新**数据：看新版本的行是不是由新代码写的。常驻程序不会自己换代码，不重启会一直跑旧版本。
- 写库的命令先指向 `fabric_check`；`ops/` 下会改库的脚本都先看 `--plan` / `--dry-run`。
- 原件只追加：版本表不许 UPDATE（只有 `fingerprint`、`replaced_by` 填一次），撤下记录用墓碑版本，不删历史。
- 本仓不连任何旧文档库；站点附件按网页读取时现抓。

## 版本怎么定（`store/records.py` 的 `fingerprint`、`_publish`）

每条原件算一个内容指纹：JSON 按键排序重写，去掉 ClinicalTrials 每次都改的 `versionHolder`，WHO 公告里同一个媒体文件链接的
两种写法（真实路径 / 全零占位）只比 `sfvrsn`，网页抓取不看 HTML
（只看解析出的标题、正文和附件清单），附件不看本机落盘路径 `store_path`；不是 JSON 的原样算。和这条记录的当前版本
（`replaced_by` 为空的那个）比：相同就不存；不同就存一个新版本，旧版本的 `replaced_by` 指向它。原件只追加，A→B→A 是第三个版本。
附件文件按 sha256 去重；定时刷新连续读到 3 条“已存且没变”就停。

## 质量等级（`clean/profile.py` · `quality_level`）

画像的 `quality` 是格式、来源可信度、实体匹配、事实核验四项状态，`route` 是分流。`/clean-text?quality=true` 把它折成一个等级给 Atlas：
`route=quarantine` → 隔离，`weak_signal` → 低；`normal` 里格式 ok 且来源可信度已知 → 高，其余 → 中。
## 代码地图：一篇资料从网站到雷达

以 NMPA（国家药监局）网站上的一篇公告为例。方框里是“文件 · 函数”，箭头右边是写进的表。
其他来源只在“抓”这一段不同（见最后）。

```text
抓 fetch/ ─────────────────────────────────────────────────────────────────────────────────────────
  run/scheduler.py · main                       每隔几秒一轮
    └ fetch/source_refresh.py · refresh_once    到点的来源建一条采集任务             → fabric_runs
                                                每个来源刷新计划的进度               → fabric_source_watches
        └ fetch/fetch_job.py · enqueue_fetch    放进 Redis 队列 extraction
  rq worker（采集工人）
    └ fetch/fetch_job.py · run_fetch_job        取任务、读来源、存版本
        └ fetch/sources.py · read_public        按来源目录 fetch/catalog.py 写的读法调读取函数
            └ fetch/site_crawler.py · read_site 网站来源；站点知识在 fetch/sites/nmpa.py
                ├ fetch/pagination.py · make_driver().iter_detail_urls   翻列表页，拿详情页网址
                ├ fetch/web_client.py · fetch_page                        打开详情页
                ├ fetch/page_parser.py · route_webpage                    取标题、日期、正文
                │   └ fetch/extractors/nmpa.py · extract_nmpa_detail      NMPA 详情页的专门提取
                └ fetch/web_client.py · download_pdf                      附件原件按 sha256 落盘（同一文件只存一份）
            每个请求都用 fetch/transport.py · get（按站点间隔限速、超时、429 重试）；读几条在读取循环里数

存 store/ ──────────────────────────────────────────────────────────────────────────────────────────
    └ store/records.py · finish_fetch → _publish
          · fetch/projection.py · project_record  从原件取标题、发布时间、事实字段（投影，纯函数）
          · store/records.py · fingerprint        原件的内容指纹；和这条记录的当前版本比：
                                                  相同 → 不存；不同 → 新版本，旧版本 replaced_by 指向它
                                                  → fabric_versions（每个版本一行，原件只追加）
                                                  → fabric_attachment_links（附件挂在哪个页面版本下）
                                                  → fabric_runs.coverage（这次读到哪、为什么停）
          连续 3 条“已存且没变”（store/records.py · stored_unchanged）就停：定时刷新只读新的

洗 clean/ ──────────────────────────────────────────────────────────────────────────────────────────
  run/clean.py · main（--loop）
    └ clean/clean_stage.py · process            用 FOR NO KEY UPDATE SKIP LOCKED 领一批没洗过的版本
        ├ clean/clean_text.py · clean_markdown  删导航和模板行、规范空白，记每段偏移 → derived_clean_text
        │   （按字段拼的正文——临床登记、openFDA 说明书和召回——每个字段一节“## 字段名”，知识库按节分块）
        ├ clean/identifiers.py · extract        国药准字、NCT、DOI…                 → derived_identifiers
        ├ clean/profile.py · profile            资料类型、证据类别、正文全不全       → derived_profiles
        ├ clean/registry_changes.py · record_versions  临床登记和上一版逐字段比   → derived_registry_changes
        └ store/index_publication.py · enqueue_versions  同一事务里登记“送知识库”   → index_publications
  小标题规则（NMPA 页面和附件同一套）：clean/headings.py（编号样式定级别、加粗问句、附件分隔行、私用区字符）；NMPA 附件清洗正文只有一个 # 标题（附件名 + 所属公告、文号、日期，知识库每块的标题路径都带它）：clean/clean_stage.py · attachment_with_parent
  run/attachments.py → clean/derived_text.py · process → clean/attachment_parse.py（v5：PDF 先读文字层 clean/pdf_text.py（表格按格读），扫描件才交 MinerU；Word 本机读 clean/office_text.py（编号、标题、合并格）；Excel clean/excel_parser.py；结果过 tidy、完整性对照，不全记 incomplete）→ derived_text

存进知识库 ─────────────────────────────────────────────────────────────────────────────────────────
  run/index.py → store/index_publication.py · run_worker → work_once（一个循环，没活就睡几秒）
        一条待办 = 一个知识库里一条记录的一份正文（同一条记录正文相同的版本、处理器升级后没变的正文，都共用一条）；
        目标写了 limit 的只收那么多条记录（抽样）；ClinicalTrials 的地点名单和结果表、港交所的列表行不进知识库
    └ store/weknora_index_client.py           经桥接服务上传清洗正文 → WeKnora，knowledge_id 写回 index_publications
      └ weknora/app.py → weknora/service.py   桥接服务本身（独立进程 18564）：经 WeKnora HTTP API 上传/停用，只读查 WeKnora 库核向量；回执在 SQLite（weknora/storage.py）

雷达从哪读 api/routers/fabric.py（只走 HTTP，前缀 /api/fabric）──────────────────────────────────────
  GET  /sources                 store/source_listing.py · listing                来源和雷达读的五项能力
  GET  /records, /versions/{id} store/records.py · list_records, read_version   原件、投影、时间
  GET  /changes                 store/records.py · list_changes                  新版本流（after=发布序号）
  GET  /version-differences     store/records.py · version_differences           每个版本的上一版
  GET  /clean-text              clean/clean_stage.py · for_versions               清洗正文和段落偏移
                                （加 quality=true 另带质量等级 clean/profile.py · quality_level：route=quarantine→隔离、
                                 weak_signal→低、normal 里格式 ok 且来源可信度已知→高、其余→中；Atlas 门槛用，雷达不加）
  GET  /derived-text            clean/derived_text.py · for_versions              附件正文
  GET  /registry-changes        clean/registry_changes.py · for_versions          临床登记逐字段差分（清洗时写）
  POST /search                  store/retrieval.py · search（WeKnora 召回，Fabric 逐条核对此刻可见的版本）
  GET  /source-health           fetch/source_refresh.py · source_health           各来源刷新计划的进度
  GET  /collection/coverage     fetch/coverage.py · table                         按入口对账表：站上多少、库里多少、差多少（清单 fetch/plates.json；同一张表命令行 ops/coverage.py，--official 现调官方数，--lint 查清单和计划对得上）
  POST /fetch → GET /runs/{id}  雷达点名补抓：同一条 run_fetch_job 链
  POST /archives                store/records.py · import_archive（场景回放的历史原件，存法和抓取一样）
  GET/PATCH /admin/sources      fetch/source_admin.py · list_sources, set_switches  来源开关（管理员口令；派活只抓两个开关都开的来源）
```

别的来源只换“抓”的那一格：`fetch/sources.py · read_public` 按来源目录里的读法分到

- 接口站点（openFDA、港交所、NCCN、Roche、bioRxiv/medRxiv、arXiv、SEC filing、RSS 新闻稿、EMA…）：仍是 `fetch/site_crawler.py`，
  拉取函数在 `fetch/sites/<站点>.py` 的 `api_fetcher`，每条 `yield fetch.api_fields.record(...)`；
- ClinicalTrials、Europe PMC、FDA 完整回应函：`fetch/sources.py` 里的公共接口读取（投影在 `fetch/projection.py`）；PubMed：同文件的 `_read_pubmed`（全文 `fetch/pubmed_fulltext.py`）；
- WHO 疫情通报 `fetch/who_don.py`、GDELT 新闻 `fetch/gdelt_news.py`、SEC 财报 `fetch/sec_xbrl.py`；本地文件 `fetch/local_files.py`。

之后的“存”和“洗”所有来源都一样。表结构在 `store/migrations/versions/`（`python -m store.migrations.runner --db fabric --apply`）。
图谱是另一个项目 Atlas，不在这个仓库；旧的图包版本（reviewed_graph、primekg_graph）按 `/versions` 照常读，不再能导入。

### WeKnora 桥接服务（weknora/）

把 Fabric 的固定版本发布到 WeKnora，并给出文档特征和检索回执。WeKnora 本身用官方镜像（部署仓库 a54b19211/ZK-radar-deploy 的 weknora/）；
桥接只调 WeKnora 的 HTTP API（上传、改元数据、取消解析、禁用分块），向量只在 WeKnora 库的强制只读事务里读，不碰 Neo4j，
所有上传关闭自动抽图、自动问题和逐篇摘要（`summary_enabled: false`：知识库里不放模型写的内容）。上传的文件名是真实标题
（WeKnora 把它放在每个分块的向量文本前面），内容就是清洗正文本身（契约 v2 起不再加注释行）。重试由 Fabric 的索引程序（run/index.py）负责。

- 运行：`WEKNORA_KDD_CONFIG=<私有 runtime.json> python -m uvicorn weknora.app:app_factory --factory --host 127.0.0.1 --port 18564 --workers 1`
  （正式用 `ops/systemd/datafabric-weknora.service`）；测试 `tests/test_weknora_bridge*.py`。只监听回环地址，单副本。
- `runtime.json`（600 权限，不进 Git）：`token`、`upstream_url`（WeKnora app，默认 `http://127.0.0.1:8080`）、`upstream_api_key`、
  `db`（WeKnora 库的 psycopg 参数，账户只读，15 秒语句超时）、`models`、`journal_path`（SQLite 回执库，持久保留）、`allowed_kb_ids`、
  `source_mappings`（`{source_instance, source_id, knowledge_base_id, scopes}`，每次授权重读）、可选 `demo_kb_ids`。
- 接口（`Authorization: Bearer <服务令牌>`；字段和错误码见 `weknora/contract.json`）：
  `POST /api/v1/kdd/publications` 发布一个固定版本（同版本重放返回同一 knowledge_id，内容不一致 409）；
  `GET /api/v1/kdd/publications/{id}` 状态（所有文本块确有启用向量才 ready）；`POST /api/v1/kdd/features` 1–100 个版本的文档向量
  （启用的原始文本块向量逐块 L2 归一后求均值再归一）；`POST /api/v1/kdd/search` 召回候选（不重排）；`POST /api/v1/kdd/rerank`
  对已核过的 1–60 段重排；`POST /api/v1/kdd/publications/{id}/disable` 撤回。
- publication_id 是 `[knowledge_base_id, source_instance, source_id, source_record_id, version_id]`（可再加 artifact_key、piece）规范 JSON
  的 SHA-256。发送前先记回执；丢响应时按上传 metadata 里的 publication_id 在 WeKnora 库里找唯一条目，找不到就 409 留 unknown，
  不盲目重发。同一个知识库里内容一模一样的另一条发布，WeKnora 当重复拒收（409）。
- 模拟实验（`is_demo=true`）只能用登记在 `demo_kb_ids` 的空 KB，真假互不可见。
