from __future__ import annotations

from pathlib import Path

import pytest

from relic import legacy
from relic.protocol import MCPServer


@pytest.fixture(scope="session")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return legacy.build(tmp_path_factory.mktemp("db") / "acme.db")


@pytest.fixture()
def server(db_path: Path) -> MCPServer:
    return MCPServer(str(db_path))
