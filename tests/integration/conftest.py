"""tests/integration 共享 fixture：测试专用数据库引导（拷问修复 2026-11-26）。

问题：集成测试直接 TRUNCATE 共享开发库 ``widgetpilot`` 的 users/sessions
（CASCADE 连带清掉开发态用户），导致 E2E/浏览器联调账号在每次全量 pytest
后消失（实测：users 表 0 行，登录全部 401）。

修法：所有集成测试统一使用专用库 ``widgetpilot_test``（各测试文件 DSN 已
批量替换）；本 conftest 在会话开始时确保库存在并对齐迁移（alembic head），
测试结束后保留库供排查（不 drop）。
"""

from __future__ import annotations

import logging
import os

import pytest
from alembic import command
from alembic.config import Config
from pg8000.native import Connection

logger = logging.getLogger(__name__)

TEST_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/widgetpilot_test"
TEST_DB = "widgetpilot_test"
ADMIN_DSN = "postgresql://widgetpilot:widgetpilot_dev@127.0.0.1:5432/postgres"
REPO_ROOT = "services/control_plane/migrations"


def _ensure_database() -> None:
    """测试库不存在则创建（幂等；连接 postgres 管理库执行）。"""
    con = Connection(
        user="widgetpilot", password="widgetpilot_dev",
        host="127.0.0.1", port=5432, database="postgres",
    )
    try:
        exists = con.run(
            "SELECT 1 FROM pg_database WHERE datname = :d", d=TEST_DB
        )
        if not exists:
            con.run('CREATE DATABASE "' + TEST_DB + '"')
    finally:
        con.close()


def _upgrade_head() -> None:
    """对齐测试库迁移到 head（幂等；alembic 版本表已最新则为空操作）。

    env.py 以 DATABASE_URL 环境变量为唯一配置来源（12-factor），ini 的
    sqlalchemy.url 会被覆盖——故经环境变量注入测试库 DSN。
    """
    os.environ["DATABASE_URL"] = TEST_DSN
    cfg = Config("services/control_plane/migrations/alembic.ini")
    command.upgrade(cfg, "head")


# collection 早期各测试的 skipif 探测（pg_available）会先于 session fixture
# 执行——建库必须在 conftest 导入期完成，否则「库不存在 → 全部 skip →
# fixture 永不触发」死锁。建库失败（PG 未起）不阻断 collection，保持 skip。
try:
    _ensure_database()
except (OSError, ConnectionError):  # PG 不可达时维持原 skip 行为（不阻断 collection）
    logger.warning("测试库 %s 引导失败（PG 未就绪？），相关集成测试将 skip", TEST_DB)


@pytest.fixture(scope="session", autouse=True)
def _test_database() -> None:
    """session 级引导：建库 + 迁移（任一失败直接让整个测试会话失败）。"""
    _ensure_database()
    _upgrade_head()
