"""Shared pytest fixtures for the FMI Codes test suite.

Strategy:
- A minimal Flask app is created with TESTING=True and a fake JWT secret.
- The database connection pool is patched out so tests never need a real Postgres
  instance.  Individual tests can inject their own execute_query side-effects via
  the `mock_db` fixture.
- Under pytest-xdist each worker gets its own Redis DB number (gw0 uses 1, gw1 uses 2, ...),
  so workers never see each other's keys; a serial run keeps the URL's own DB.
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit, urlunsplit

import pytest

# Make sure `backend/` is on sys.path so that `from app... import ...` works.
BACKEND_DIR = Path(__file__).parent.parent / "backend"
sys.path.insert(0, str(BACKEND_DIR))


def _give_this_worker_its_own_redis_db():
    # At import, before collection: several test modules copy REDIS_URL when they are imported.
    # REDIS_SENTINELS wins over REDIS_URL in the app and is not isolated here.
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    url = os.environ.get("REDIS_URL")
    if not worker or not url:
        return
    db = int(worker.removeprefix("gw")) + 1
    if db > 15:
        raise RuntimeError(
            f"xdist worker {worker} would need Redis DB {db}, past the default 16 (0 to 15). "
            "Run with fewer workers."
        )
    parts = urlsplit(url)
    if parts.scheme not in ("redis", "rediss"):
        raise RuntimeError(
            f"REDIS_URL must be a redis:// or rediss:// URL to run with xdist, not {parts.scheme}://"
        )
    # A db query beats the path in redis-py, so it goes; the other parameters stay as written.
    query = "&".join(p for p in parts.query.split("&") if p and p.split("=", 1)[0] != "db")
    os.environ["REDIS_URL"] = urlunsplit(parts._replace(path=f"/{db}", query=query))


_give_this_worker_its_own_redis_db()


@pytest.fixture(autouse=True)
def _fresh_redis_breaker():
    """The Redis breaker is per process, so one slow call would open it for later tests."""
    from app.services import redis_client

    redis_client.reset_client()
    yield
    redis_client.reset_client()


# ---------------------------------------------------------------------------
# App fixture — creates a Flask app with TESTING mode, no real DB
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def app():
    """Session-scoped minimal Flask app (no real DB pool)."""
    # Patch init_database so the factory never tries to open a Postgres connection
    with patch("app.database.init_database"):
        from app import create_app

        flask_app = create_app("testing")
        flask_app.config.update(
            TESTING=True,
            SECRET_KEY="test-secret-key-that-is-at-least-32-bytes-long",
            JWT_SECRET_KEY="test-jwt-secret-key-that-is-at-least-32-bytes-long",
            JWT_EXPIRY_DAYS=3,
        )

    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture()
def app_ctx(app):
    """Push an application context for the duration of a test."""
    with app.app_context():
        yield app


@pytest.fixture()
def client(app):
    """Flask test client."""
    return app.test_client()


# ---------------------------------------------------------------------------
# DB mock helper — patches execute_query / execute_insert / execute_update
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_db():
    """Returns a namespace of MagicMocks that replace the DB helper functions.

    Usage in a test::

        def test_something(app_ctx, mock_db):
            mock_db.execute_query.return_value = [{"id": 1}]
            ...
    """
    mocks = MagicMock()
    with (
        patch("app.database.execute_query", mocks.execute_query),
        patch("app.database.execute_insert", mocks.execute_insert),
        patch("app.database.execute_update", mocks.execute_update),
        patch("app.database.get_db_cursor", mocks.get_db_cursor),
    ):
        yield mocks
