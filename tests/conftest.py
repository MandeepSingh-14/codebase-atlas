from pathlib import Path

import pytest

from codemap.parser.ast_parser import parse_repo


@pytest.fixture(scope="session")
def sample_pkg_root() -> Path:
    return Path(__file__).parent / "fixtures" / "sample_pkg"


@pytest.fixture(scope="session")
def parsed_sample(sample_pkg_root):
    return parse_repo(sample_pkg_root)


@pytest.fixture(autouse=True)
def _clean_security_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEMAP_DB", str(tmp_path / "atlas.db"))
    for var in ("CODEMAP_PASSWORD", "CODEMAP_ALLOW_LOCAL", "CODEMAP_LOCAL_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CODEMAP_RATE_LIMIT", "0")
