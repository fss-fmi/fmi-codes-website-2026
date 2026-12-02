"""E2E test fixtures — require a live PostgreSQL test database.

Tests under tests/e2e/ are automatically skipped when Postgres is not
reachable.  To run them:

    # Start local Postgres (or docker-compose.dev.yml)
    # Create the test database:
    psql -U postgres -c "CREATE DATABASE fmi_hackathon_2026_test;"

    # Then run (schema is applied automatically on first run):
    pytest tests/e2e/ -v

    # Or point at a different DB:
    TEST_DATABASE_URL=postgresql://user:pw@host/testdb pytest tests/e2e/

    # In parallel, as CI runs it: each worker creates its own <db>_gwN, so the
    # user needs CREATEDB.
    pytest tests/e2e/ -n 4

Importing this module lowers bcrypt to cost 4 (its minimum) for the whole pytest process.
Production keeps cost 12; a cost-12 hash took ~0.27 s on the CI runner, three quarters of the
E2E run.
"""

import os
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import flask
import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

# ── Path bootstrap ─────────────────────────────────────────────────────────
BACKEND_DIR = Path(__file__).parent.parent.parent / "backend"
sys.path.insert(0, str(BACKEND_DIR))

# ── bcrypt cost ────────────────────────────────────────────────────────────
from app.services import auth_service

auth_service.BCRYPT_ROUNDS = 4
# The login route hashes its timing dummy on import; redo it if that already happened.
if "app.routes.auth" in sys.modules:
    sys.modules["app.routes.auth"]._DUMMY_HASH = auth_service.hash_password(
        "__timing_dummy__", shed=False
    )

# ── DB constants ───────────────────────────────────────────────────────────
_DEFAULT_TEST_DB = "postgresql://postgres:postgres@localhost:5432/fmi_hackathon_2026_test"
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", _DEFAULT_TEST_DB)

SCHEMA_PATH = BACKEND_DIR / "database" / "schema.sql"
MIGRATIONS_DIR = BACKEND_DIR / "database" / "migrations"

# ── Seed data used across all E2E tests ────────────────────────────────────
_UNIV_NAME = "E2E Test University"
_SPEC_NAME = "E2E Test Specialty"

# Three mentors are required so that preference-submission tests can rank exactly 3.
_MENTOR_SEEDS = [
    {"first": "Alpha", "last": "Mentor", "email": "alpha@mentor.test", "company": "AlphaCorp"},
    {"first": "Beta", "last": "Mentor", "email": "beta@mentor.test", "company": "BetaCorp"},
    {"first": "Gamma", "last": "Mentor", "email": "gamma@mentor.test", "company": "GammaCorp"},
]

DEFAULT_PW = "SecurePass1!"
DEFAULT_COURSE = "Bachelor 1st Year"

# ── Admin credentials (matched to flask_app config) ────────────────────────
ADMIN_EMAIL = "admin@fmicodes.bg"
ADMIN_PW = "test-admin-pw!"


# ═══════════════════════════════════════════════════════════════════════════
# Session fixtures
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture(scope="session")
def db_url():
    """Skip every test in this directory if Postgres is unreachable.

    Under pytest-xdist each worker gets its own database, `<base>_gwN`, dropped and created
    again on every run so no state or stale schema survives. Creating it never skips: a
    failure there raises, or every E2E test would pass by skipping.
    """
    try:
        conn = psycopg2.connect(TEST_DB_URL, connect_timeout=3)
    except Exception as exc:
        pytest.skip(
            f"Test PostgreSQL not reachable ({exc}).\n"
            "Set TEST_DATABASE_URL or start PostgreSQL to run E2E tests."
        )
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        conn.close()
        return TEST_DB_URL
    try:
        parts = urlsplit(TEST_DB_URL)
        if parts.scheme not in ("postgresql", "postgres"):
            raise ValueError("TEST_DATABASE_URL must be a postgresql:// URL to run with xdist")
        name = f"{unquote(parts.path.lstrip('/'))}_{worker}"
        if len(name.encode()) > 63:
            raise ValueError(
                f"worker database {name!r} is past Postgres's 63-byte name limit, which would "
                "cut every worker's name to the same one; use a shorter TEST_DATABASE_URL name"
            )
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    finally:
        conn.close()
    return urlunsplit(parts._replace(path="/" + quote(name)))


@pytest.fixture(scope="session")
def db_conn(db_url):
    """Session-level raw psycopg2 connection for schema setup and cleanup."""
    conn = psycopg2.connect(db_url, cursor_factory=RealDictCursor)
    conn.autocommit = True
    yield conn
    conn.close()


@pytest.fixture(scope="session")
def _schema_applied(db_conn):
    """Apply the full schema SQL to the test database once per session.

    The schema is skipped if already present; the migrations always run (each is
    safe to re-run), so a test database created before a migration catches up.
    """
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT EXISTS("
            "  SELECT 1 FROM information_schema.tables"
            "  WHERE table_schema = 'public' AND table_name = 'participants'"
            ")"
        )
        if not cur.fetchone()["exists"]:
            cur.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def seeds(db_conn, _schema_applied):
    """Seed test-specific lookup data once per session.  Returns IDs dict."""
    # Import here so BACKEND_DIR is already on sys.path
    from app.services.auth_service import hash_password

    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO universities (name, city, country, is_seed) VALUES (%s, %s, %s, TRUE) "
            "ON CONFLICT (name) DO UPDATE SET is_seed = TRUE RETURNING id",
            (_UNIV_NAME, "Sofia", "Bulgaria"),
        )
        univ_id = cur.fetchone()["id"]

        cur.execute(
            "INSERT INTO specialties (name, is_seed) VALUES (%s, TRUE) "
            "ON CONFLICT (name) DO UPDATE SET is_seed = TRUE RETURNING id",
            (_SPEC_NAME,),
        )
        spec_id = cur.fetchone()["id"]

        pw_hash = hash_password("mentor123")
        mentor_ids = []
        for m in _MENTOR_SEEDS:
            cur.execute(
                """INSERT INTO mentors
                       (first_name, last_name, email, phone_number, company_name,
                        password_hash, status)
                   VALUES (%s, %s, %s, '0888000000', %s, %s, 'active')
                   ON CONFLICT (email) DO UPDATE SET status = 'active'
                   RETURNING id""",
                (m["first"], m["last"], m["email"], m["company"], pw_hash),
            )
            mentor_ids.append(cur.fetchone()["id"])

    return {"univ_id": univ_id, "spec_id": spec_id, "mentor_ids": mentor_ids}


@pytest.fixture(scope="session")
def flask_app(db_url, seeds):
    """Session-scoped Flask app pointing at the test PostgreSQL database."""
    # Override the DATABASE_URL env var before any config class is evaluated.
    os.environ["DATABASE_URL"] = db_url

    # Patch TestingConfig at the class level so init_database connects to the
    # right DB regardless of what was cached at import time.
    import config as _cfg
    from app.database import close_pool

    _cfg.TestingConfig.DATABASE_URL = db_url

    from app import create_app
    from app.services.auth_service import hash_password as _hash_pw

    app = create_app("testing")
    app.config.update(
        TESTING=True,
        SECRET_KEY="e2e-secret-key-that-is-at-least-32-bytes-long!",
        JWT_SECRET_KEY="e2e-jwt-secret-key-that-is-at-least-32-bytes-long!",
        JWT_EXPIRY_DAYS=3,
        DATABASE_URL=db_url,
        ADMIN_EMAIL=ADMIN_EMAIL,
        ADMIN_PASSWORD_HASH=_hash_pw(ADMIN_PW),
        SLACK_EVENTS_WEBHOOK_URL="",
        # Every registration sends a verification email; never let tests reach real SMTP.
        MAIL_PASSWORD="",
        # RATELIMIT_ENABLED already False via TestingConfig — set again to be safe
        RATELIMIT_ENABLED=False,
        DB_POOL_MIN=1,
        DB_POOL_MAX=5,
        DB_POOL_TIMEOUT=5,
    )

    yield app

    close_pool()


# ═══════════════════════════════════════════════════════════════════════════
# Per-test fixtures
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def clean_db(db_conn, flask_app):
    """Truncate all entity tables before each E2E test.

    Universities, specialties, and mentors are deliberately preserved —
    they're seeded once per session.  The matching_state row is reset to
    is_confirmed=FALSE, and the feature flags to registration and preference
    submission open, everything else off, no schedules.
    """
    _wipe_entities(db_conn)
    _reset_caches()
    yield
    # Post-test wipe is optional but keeps the DB tidy between runs.
    _wipe_entities(db_conn)
    _reset_caches()


def _wipe_entities(conn):
    """Truncate all per-test entity tables atomically.

    TRUNCATE ... CASCADE:
    - Bypasses all row-level triggers (including trig_prevent_team_deletion),
      avoiding the "Cannot delete team with active participants" exception.
    - Handles circular FKs (participants ↔ teams) without manual NULL-outs.
    - Cascades to referencing tables (team_join_requests, team_mentors, etc.)
      so explicit ordering is unnecessary.
    - Seeds tables (universities, specialties, mentors) are NOT cascade-targets
      because they reference nothing — they're only referenced BY participants.
    """
    with conn.cursor() as cur:
        cur.execute(
            "TRUNCATE TABLE "
            "  password_reset_tokens, "
            "  email_verification_tokens, "
            "  team_join_requests, "
            "  team_mentor_preferences, "
            "  mentor_team_preferences, "
            "  team_mentors, "
            "  participants, "
            "  teams "
            "RESTART IDENTITY CASCADE"
        )
        cur.execute(
            "INSERT INTO matching_state (id, is_confirmed) VALUES (1, FALSE) "
            "ON CONFLICT (id) DO UPDATE SET is_confirmed = FALSE, confirmed_at = NULL"
        )
        cur.execute(
            "UPDATE feature_flags SET enabled = (name IN ('registration_open', 'preferences_open')),"
            " scheduled_value = NULL, scheduled_at = NULL"
        )


def _reset_caches():
    """Flush the Redis cache keys so tests see fresh DB/file data.

    Fail-open: if Redis is unavailable the delete is a no-op and the caches
    simply expire via their short TTLs, so tests must not depend on this
    succeeding.
    """
    try:
        from app.services.redis_client import redis_del

        redis_del(
            "cache:mentors:public",
            "cache:rankings:legacy",
            "cache:rankings:teams",
            "cache:regulations",
            "cache:lookups:universities",
            "cache:lookups:specialties",
            "cache:teams:registered",
        )
        from app.services.feature_flag_service import invalidate_cache

        # Versioned key: bump it, as a real switch does, rather than delete it.
        invalidate_cache()
    except Exception:
        pass


@pytest.fixture()
def set_flag(db_conn):
    """Return a setter that writes a feature flag straight to the DB and drops the
    flag cache. clean_db restores the defaults after the test."""

    def _set(name, enabled):
        with db_conn.cursor() as cur:
            cur.execute(
                "UPDATE feature_flags SET enabled = %s, updated_at = NOW() WHERE name = %s",
                (enabled, name),
            )
            assert cur.rowcount == 1, name
        _reset_caches()

    return _set


@pytest.fixture()
def client(flask_app):
    """Per-test Flask test client (fresh cookie jar)."""
    with flask_app.test_client() as c:
        yield c


# ═══════════════════════════════════════════════════════════════════════════
# Helper utilities (imported by test modules)
# ═══════════════════════════════════════════════════════════════════════════


def make_payload(
    n: int,
    *,
    univ_id: int,
    spec_id: int,
    password: str = DEFAULT_PW,
    course: str = DEFAULT_COURSE,
    **overrides,
) -> dict:
    """Build a valid participant registration payload numbered N."""
    payload = {
        "first_name": f"First{n}",
        "last_name": f"Last{n}",
        "email": f"user{n}@e2e.test",
        "password": password,
        "phone_number": f"088800{n:04d}",
        "faculty_number": f"FAC{n:06d}",
        "course": course,
        "specialty_id": spec_id,
        "university_id": univ_id,
    }
    payload.update(overrides)
    return payload


def register(client, n: int, seeds: dict, **overrides) -> "flask.Response":
    """POST /api/auth/register for participant N."""
    return client.post(
        "/api/auth/register",
        json=make_payload(n, univ_id=seeds["univ_id"], spec_id=seeds["spec_id"], **overrides),
    )


def register_extra(client, seeds: dict) -> "flask.Response":
    """Register a one-off filler participant with UUID-based unique credentials.

    Use this instead of numbered register() calls whenever a test only needs an
    extra team member and has no reason to refer to that participant by index.
    Guarantees collision-free credentials regardless of test order or parallelism.
    """
    uid = uuid.uuid4().hex[:12]
    payload = {
        "first_name": "Filler",
        "last_name": uid.upper(),
        "email": f"filler-{uid}@e2e.test",
        "password": DEFAULT_PW,
        "phone_number": f"07{uid[:9]}",
        "faculty_number": f"F{uid[:7].upper()}",
        "course": DEFAULT_COURSE,
        "specialty_id": seeds["spec_id"],
        "university_id": seeds["univ_id"],
    }
    return client.post("/api/auth/register", json=payload)


def register_extra_and_token(client, seeds: dict) -> str:
    """Register a filler participant and return their JWT. See register_extra()."""
    rv = register_extra(client, seeds)
    assert rv.status_code == 201, rv.get_json()
    token = _extract_token(rv)
    assert token, "No token cookie after filler registration"
    return token


def _extract_token(response) -> str | None:
    """Pull the JWT value out of the Set-Cookie response header."""
    for cookie_str in response.headers.getlist("Set-Cookie"):
        if "token=" in cookie_str:
            return cookie_str.split("token=", 1)[1].split(";")[0]
    return None


def login_token(client, email: str, password: str, role: str = "participant") -> str:
    """Login and return the JWT string from the Set-Cookie header."""
    rv = client.post(
        "/api/auth/login",
        json={"email": email, "password": password, "role": role},
    )
    assert rv.status_code == 200, rv.get_json()
    token = _extract_token(rv)
    assert token, "No token cookie returned by login"
    return token


def register_and_token(client, n: int, seeds: dict, **overrides) -> str:
    """Register participant N and return their JWT from the cookie."""
    rv = register(client, n, seeds, **overrides)
    assert rv.status_code == 201, rv.get_json()
    token = _extract_token(rv)
    assert token, "No token cookie after registration"
    return token


def create_active_registered_team(client, token, flask_app, seeds, name="Admin Reg Team"):
    """Create a 3-member team that auto-activates and auto-registers."""
    rv = client.post("/api/teams", json={"team_name": name}, headers=bearer(token))
    assert rv.status_code == 201, f"create team failed: {rv.get_data(as_text=True)}"
    team_id = rv.get_json()["team"]["id"]
    join_code = rv.get_json()["team"]["join_code"]
    for _ in range(2):
        with flask_app.test_client() as cx:
            tok = register_extra_and_token(cx, seeds)
            rv_join = cx.post("/api/teams/join", json={"join_code": join_code}, headers=bearer(tok))
            assert rv_join.status_code == 200, (
                f"join failed: {rv_join.status_code} {rv_join.get_data(as_text=True)}"
            )
    # Verify the team is now active (auto-activated at 3 members)
    team_status = client.get(f"/api/teams/{team_id}", headers=bearer(token)).get_json()["team"][
        "status"
    ]
    assert team_status == "active", f"Expected active team, got status={team_status!r}"
    return team_id


def registered_teams(flask_app, seeds, names) -> list[tuple[int, str]]:
    """One registered team per name, each from its own client: [(team_id, captain token)]."""
    teams = []
    for i, name in enumerate(names, 1):
        with flask_app.test_client() as c:
            token = register_and_token(c, i, seeds)
            teams.append((create_active_registered_team(c, token, flask_app, seeds, name), token))
    return teams


def bearer(token: str) -> dict:
    """Return an Authorization header dict for the given token."""
    return {"Authorization": f"Bearer {token}"}


def admin_token(flask_app) -> str:
    """Generate an admin JWT directly (no DB lookup needed)."""
    with flask_app.app_context():
        from app.services.auth_service import generate_token

        return generate_token(0, "admin")


def mentor_token_for(flask_app, mentor_id: int) -> str:
    """Generate a mentor JWT directly."""
    with flask_app.app_context():
        from app.services.auth_service import generate_token

        return generate_token(mentor_id, "mentor")


def new_client(flask_app):
    """Context manager that yields a brand-new test client (separate cookie jar)."""
    return flask_app.test_client()
