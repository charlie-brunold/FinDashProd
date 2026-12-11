import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    # every test uses its own database and the offline rules unless it sets a fake model
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("FINDASH_SWING_THRESHOLD", raising=False)
    monkeypatch.setenv("FINDASH_DB", str(tmp_path / "test.db"))


@pytest.fixture
def db():
    from app.deals import storage

    connection = storage.connect()
    yield connection
    connection.close()


@pytest.fixture
def client():
    from main import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def demo_files():
    demo = ROOT / "demo"
    return (
        ("bean_and_barrel_financials.xlsx", (demo / "bean_and_barrel_financials.xlsx").read_bytes()),
        ("bean_and_barrel_cim.pdf", (demo / "bean_and_barrel_cim.pdf").read_bytes()),
    )
