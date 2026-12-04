"""A password change or reset ends older sessions on the very next request (#340).

The revocation epoch (tokens_valid_from) is cached for about 45 s. Readers fill an empty
key with SET NX and the two password writes store the epoch they committed, so a request
that read the old epoch before the commit can't put it back. Redis is a dict-backed fake
client behind the real redis_client helpers and breaker; the database is faked per test.
"""

import contextlib
import logging
from datetime import UTC, datetime, timedelta

import bcrypt
import pytest
from app.services import redis_client
from app.services.auth_service import generate_token
from app.utils.auth_decorators import _token_predates_revocation_epoch, cache_revocation_epoch
from redis.exceptions import ConnectionError as RedisConnectionError

RIGHT_GUESS = "right-guess-1234"
NEW_GUESS = "brand-new-guess-5678"
FAST_HASH = bcrypt.hashpw(RIGHT_GUESS.encode(), bcrypt.gensalt(rounds=4)).decode()
KEY = "cache:epoch:participant:1"
EPOCH_TTL = range(30, 61)
EPOCH = datetime(2026, 12, 4, 10, 0, 0, 750000, tzinfo=UTC)
SAME_SECOND = int(EPOCH.timestamp())


class FakeRedis:
    """The commands the epoch cache and the token blocklist send, over a dict."""

    def __init__(self):
        self.store = {}
        self.writes = []

    def get(self, name):
        return self.store.get(name)

    def set(self, name, value, ex=None, nx=False, **_):
        self.writes.append(("SET", name, value, ex, nx))
        if nx and name in self.store:
            return None
        self.store[name] = value
        return True

    def setex(self, name, time, value):
        self.writes.append(("SETEX", name, value, time, False))
        self.store[name] = value
        return True

    def delete(self, *names):
        return sum(self.store.pop(name, None) is not None for name in names)

    def exists(self, *names):
        return sum(name in self.store for name in names)

    def writes_to(self, name):
        return [(verb, value, ttl, nx) for verb, key, value, ttl, nx in self.writes if key == name]


def use_fake_redis(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.delenv("REDIS_SENTINELS", raising=False)
    fake = FakeRedis()
    monkeypatch.setattr("redis.from_url", lambda *_a, **_k: fake)
    redis_client.reset_client()
    return fake


@pytest.fixture()
def fake_redis(monkeypatch):
    yield use_fake_redis(monkeypatch)
    redis_client.reset_client()


def count_reads(monkeypatch, tokens_valid_from, then=None):
    """Answers the reader's Postgres read with *tokens_valid_from*, running *then* first."""
    reads = []

    def execute_query(*_a, **_k):
        reads.append(1)
        if then:
            then()
        return {"tokens_valid_from": tokens_valid_from}

    monkeypatch.setattr("app.database.execute_query", execute_query)
    return reads


def predates(iat):
    return _token_predates_revocation_epoch({"role": "participant", "user_id": 1, "iat": iat})


# ---------------------------------------------------------------------------
# The race: a reader that read before the commit fills after the write
# ---------------------------------------------------------------------------


def test_a_fill_never_replaces_the_epoch_a_password_change_stored(app_ctx, fake_redis, monkeypatch):
    now = datetime.now(UTC)
    new_epoch = now.isoformat()

    def password_change_commits_and_stores_its_epoch():
        fake_redis.store[KEY] = new_epoch

    reads = count_reads(monkeypatch, None, then=password_change_commits_and_stores_its_epoch)
    old_session = int(now.timestamp()) - 60

    assert predates(old_session) is False
    assert fake_redis.store[KEY] == new_epoch
    assert predates(old_session) is True
    assert reads == [1]


# ---------------------------------------------------------------------------
# The writers store the epoch they committed
# ---------------------------------------------------------------------------


class FakeDb:
    """Answers the password routes' reads and records the epochs their UPDATEs write."""

    def __init__(self):
        self.epochs = []

    def execute_query(self, _app, sql, params=None, fetch_one=False, **_):
        if "tokens_valid_from" in sql:
            self.epochs.append(params[1])
            return None
        return {"id": 1, "password_hash": FAST_HASH}

    @contextlib.contextmanager
    def get_db_cursor(self, *_a, **_k):
        db = self

        class Cursor:
            def execute(self, sql, params=None):
                if "tokens_valid_from" in sql:
                    db.epochs.append(params[1])

            def fetchone(self):
                expires = datetime.now(UTC) + timedelta(hours=1)
                return {"id": 9, "user_id": 1, "expires_at": expires}

        yield Cursor()


def use_fake_db(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr("app.routes.auth.execute_query", fake.execute_query)
    monkeypatch.setattr("app.routes.auth.get_db_cursor", fake.get_db_cursor)
    return fake


@pytest.fixture()
def db(monkeypatch):
    return use_fake_db(monkeypatch)


def assert_stored_the_committed_epoch(fake_redis, db):
    [epoch] = db.epochs
    assert fake_redis.store[KEY] == epoch.isoformat()
    [(_verb, _value, ttl, nx)] = fake_redis.writes_to(KEY)
    assert ttl in EPOCH_TTL
    assert nx is False


def test_a_password_change_stores_the_epoch_it_committed(app, client, fake_redis, db):
    fake_redis.store[KEY] = "none"
    with app.app_context():
        token = generate_token(1, "participant")
    response = client.patch(
        "/api/auth/change-password",
        json={"current_password": RIGHT_GUESS, "new_password": NEW_GUESS},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert_stored_the_committed_epoch(fake_redis, db)


def test_a_password_reset_stores_the_epoch_it_committed(client, fake_redis, db):
    fake_redis.store[KEY] = "none"
    response = client.post(
        "/api/auth/reset-password/confirm",
        json={"token": "abc", "new_password": NEW_GUESS, "role": "participant"},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert_stored_the_committed_epoch(fake_redis, db)


def test_a_naive_epoch_is_stored_as_utc(app_ctx, fake_redis):
    cache_revocation_epoch("participant", 1, EPOCH.replace(tzinfo=None))
    assert fake_redis.store[KEY] == "2026-12-04T10:00:00.750000+00:00"


def test_an_epoch_write_redis_refuses_is_logged(app_ctx, fake_redis, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.utils.auth_decorators")

    def redis_is_down(*_a, **_k):
        raise RedisConnectionError("refused")

    monkeypatch.setattr(fake_redis, "set", redis_is_down)
    monkeypatch.setattr(fake_redis, "setex", redis_is_down)
    cache_revocation_epoch("participant", 1, EPOCH)
    assert "Revocation epoch of participant 1 NOT cached: Redis is down" in caplog.text


def test_an_epoch_write_without_redis_configured_logs_nothing(app_ctx, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="app.utils.auth_decorators")
    for name in ("REDIS_URL", "REDIS_SENTINELS", "REDIS_MASTER_NAME"):
        monkeypatch.delenv(name, raising=False)
    redis_client.reset_client()
    try:
        cache_revocation_epoch("participant", 1, EPOCH)
    finally:
        redis_client.reset_client()
    assert "NOT cached" not in caplog.text


# ---------------------------------------------------------------------------
# The reader's three cache states
# ---------------------------------------------------------------------------


def test_no_epoch_cached_passes_without_a_read(app_ctx, fake_redis, monkeypatch):
    reads = count_reads(monkeypatch, EPOCH)
    fake_redis.store[KEY] = "none"
    assert predates(SAME_SECOND - 60) is False
    assert reads == []


def test_a_cached_epoch_is_compared_at_whole_seconds(app_ctx, fake_redis, monkeypatch):
    reads = count_reads(monkeypatch, None)
    fake_redis.store[KEY] = EPOCH.isoformat()
    assert predates(SAME_SECOND) is False
    assert predates(SAME_SECOND - 1) is True
    assert reads == []


def test_an_unreadable_cached_epoch_is_answered_from_postgres_and_kept(
    app_ctx, fake_redis, monkeypatch
):
    """Never deleted: another request's delete could land after a password write stored
    its epoch, and a stale SET NX fill would then put the old epoch back."""
    reads = count_reads(monkeypatch, EPOCH)
    fake_redis.store[KEY] = "not-an-epoch"
    assert predates(SAME_SECOND - 1) is True
    assert predates(SAME_SECOND) is False
    assert reads == [1, 1]
    assert fake_redis.store[KEY] == "not-an-epoch"
    assert all(nx for _verb, _value, _ttl, nx in fake_redis.writes_to(KEY))


@pytest.mark.parametrize(
    ("tokens_valid_from", "cached", "revoked"),
    [
        (None, "none", False),
        (EPOCH.replace(tzinfo=None), "2026-12-04T10:00:00.750000+00:00", True),
    ],
    ids=["no-epoch", "naive-epoch"],
)
def test_a_miss_reads_postgres_once_and_fills_only_an_empty_key(
    app_ctx, fake_redis, monkeypatch, tokens_valid_from, cached, revoked
):
    reads = count_reads(monkeypatch, tokens_valid_from)
    assert predates(SAME_SECOND - 1) is revoked
    assert predates(SAME_SECOND - 1) is revoked
    assert reads == [1]
    [(verb, value, ttl, nx)] = fake_redis.writes_to(KEY)
    assert (verb, value, nx) == ("SET", cached, True)
    assert ttl in EPOCH_TTL
