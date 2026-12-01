"""pytest 公共夹具：每个测试函数拿到干净的 SQLite + TestClient。"""
from __future__ import annotations

import os
import tempfile

# 在导入 app 之前指定独立测试库，避免污染本地 data/subtitles.db。
_TEST_DIR = tempfile.mkdtemp(prefix="errata-pytest-")
os.environ["DB_PATH"] = os.path.join(_TEST_DIR, "test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture
def client():
    init_db()
    with TestClient(app) as c:
        c.post("/api/reset")
        yield c
