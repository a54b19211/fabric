"""
tests/ 共享 fixtures —— 所有 mock，不连接数据库。
"""
import os
import sys
from pathlib import Path

# 将项目根目录加入 sys.path，确保测试能 import 项目模块
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def mock_session():
    """返回一个 MagicMock 封装的 SQLAlchemy Session，用于注入 repository 函数。"""
    session = MagicMock()
    session.query.return_value = session
    session.filter.return_value = session
    session.filter_by.return_value = session
    session.join.return_value = session
    session.outerjoin.return_value = session
    session.order_by.return_value = session
    session.group_by.return_value = session
    session.having.return_value = session
    session.limit.return_value = session
    session.offset.return_value = session
    session.distinct.return_value = session
    session.all.return_value = []
    session.first.return_value = None
    session.one_or_none.return_value = None
    session.count.return_value = 0
    session.scalar.return_value = None
    return session


@pytest.fixture
def mock_engine():
    """Mock create_engine，阻止真实数据库连接。"""
    with patch("sqlalchemy.create_engine") as mock:
        yield mock


@pytest.fixture(autouse=True)
def _no_quiet_hold(monkeypatch, tmp_path):
    """禁读标记文件（服务器上 M42、M43 在采的时候真的放着）不影响测试：指向一个不存在的路径。"""
    from ops import recollect

    monkeypatch.setattr(recollect, "QUIET_HOLD", tmp_path / "no-quiet-hold")


@pytest.fixture(autouse=True)
def _own_rate_dir(monkeypatch, tmp_path):
    """The rate gate keeps its state in DATAFABRIC_RATE_DIR. A test gets an empty one, so it does not wait for
    another test's last request."""
    monkeypatch.setenv("DATAFABRIC_RATE_DIR", str(tmp_path / "rate"))
    monkeypatch.setenv("DATAFABRIC_WATCHES", "[]")  # 测试不用来源目录里的定时刷新计划；要的自己设



@pytest.fixture(autouse=True)
def _clean_service_env(monkeypatch):
    """服务的环境（runtime.env，经 scripts/fabric.sh run 载入）带着 MinerU 模式、云端令牌和代理变量；这些会改变代码的走向，
    漏进测试就让测试按服务的配置跑、而不是按测试自己的设定。每个测试开始前清掉；要的测试自己 setenv。"""
    for name in list(os.environ):
        if name.startswith("DATAFABRIC_MINERU_") or name.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}:
            monkeypatch.delenv(name, raising=False)
