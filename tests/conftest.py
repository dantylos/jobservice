from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch):
    """CLI tests must not pick up the developer's own .env."""
    monkeypatch.setattr("jobservice.cli.load_dotenv", lambda: None)


@pytest.fixture
def fixture():
    def read(name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    return read
