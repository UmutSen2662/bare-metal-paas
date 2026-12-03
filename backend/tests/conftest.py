import os
import pathlib
import tempfile

# Point the app at throwaway state before importing modules that read it.
_TEST_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="bmp-tests-"))
os.environ["BMP_DB_PATH"] = str(_TEST_ROOT / "test.db")
os.environ["BMP_STATE_DIR"] = str(_TEST_ROOT / "state")
os.makedirs(os.environ["BMP_STATE_DIR"], exist_ok=True)

import database  # noqa: E402
import main  # noqa: E402
import pytest  # noqa: E402
import system_ops  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _init_db():
    database.init_db()


@pytest.fixture(autouse=True)
def _clean_state():
    with database.get_session() as session:
        session.execute(delete(database.App))
        session.execute(delete(database.Setting))
        session.commit()

    for path in pathlib.Path(system_ops.STATE_DIR).glob("bmp_deploy_*"):
        path.unlink()

    main._inflight.clear()
    yield


@pytest.fixture(autouse=True)
def _stable_mise(monkeypatch):
    monkeypatch.setattr(system_ops, "MISE_PATH", "/usr/local/bin/mise")


@pytest.fixture
def client(monkeypatch):
    # The lifespan syncs Caddy over HTTP; not needed for route tests.
    monkeypatch.setattr(system_ops, "update_caddy_config", lambda: None)
    with TestClient(main.app) as test_client:
        yield test_client


@pytest.fixture
def make_app():
    def _make(**overrides):
        data = {
            "name": "demo",
            "repo_url": "https://github.com/example/demo",
            "domain": "demo.example.com",
            "port": 8000,
            "build_command": "npm install",
            "start_command": "npm start",
            "language_version": "node@20",
        }
        data.update(overrides)
        return database.App(**data)

    return _make
