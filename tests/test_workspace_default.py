"""Docker/Linux 下的默认工作区兼容：不能把 Redis 里/浏览器里遗留的 C:\\ 旧路径当默认。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from minicode.service import create_app
from minicode.service.app import is_usable_workspace
from minicode.service.store import InMemoryStore


@pytest.mark.skipif(os.name == "nt", reason="Windows 上 C:\\ 是合法默认工作区")
def test_windows_workspace_path_is_filtered_on_linux():
    assert not is_usable_workspace(r"C:\old\workspace")


@pytest.mark.skipif(os.name == "nt", reason="Windows 上 C:\\ 是合法默认工作区")
def test_windows_default_workspace_falls_back_on_linux():
    app = create_app(store=InMemoryStore(), default_workspace=Path(r"C:\old\workspace"))
    client = TestClient(app)
    body = client.get("/workspaces").json()
    assert body["default"] != r"C:\old\workspace"
    assert Path(body["default"]).name == "workspace"
    assert Path(body["default"]).is_dir()
