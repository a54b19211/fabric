"""FDA 警告信（Warning Letters）站点配置（API 型：列表走官网表格的数据接口，一封信一页网页）。"""
from fetch.extractors.fda.warning_letters import iter_warning_letters

SITE_KEY = "fda_warning_letters"

CONFIG = {
    "name": "FDA Warning Letters",
    "source_type": "api",
    "url_pattern": "fda.gov/inspections-compliance-enforcement-and-criminal-investigations/warning-letters",
    "api": {"max_records": 0},
    "api_fetcher": iter_warning_letters,
    "uid_field": "",  # 拉取函数自己给记录号（信的网址路径）
    "field_map": {},
}
