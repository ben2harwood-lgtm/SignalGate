"""Pytest fixtures. Configures an isolated temp SQLite DB before importing the
app so the prototype's module-level engine points at test data."""
from __future__ import annotations

import os
import tempfile

import pytest

# --- Configure environment BEFORE importing app modules -------------------
_TMP_DB = os.path.join(tempfile.gettempdir(), "signalgate_test.db")
os.environ["DATABASE_URL"] = os.getenv(
    "SIGNALGATE_TEST_DATABASE_URL",
    f"sqlite:///{_TMP_DB}",
)
os.environ["ADMIN_TELEGRAM_IDS"] = "999"
os.environ["SIGNAL_PROVIDER_TELEGRAM_IDS"] = "777"
os.environ["EA_API_KEY"] = "test-ea-key"
os.environ["TELEGRAM_BOT_TOKEN"] = ""  # disable outbound telegram
os.environ["DEFAULT_SIGNAL_EXPIRY_MINUTES"] = "5"
os.environ["SIGNAL_EXTRACTOR"] = "fake"  # keep screenshot tests offline/deterministic

from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app, seed_settings  # noqa: E402
import app.main as main_module  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Id": "999"}
PROVIDER_HEADERS = {"X-Signal-Provider-Id": "777"}
EA_HEADERS = {"X-EA-API-Key": "test-ea-key"}

_POSTGRESQL_DDL_LOCK_TIMEOUT = "5s"
_POSTGRESQL_DIAGNOSTIC_STATEMENT_TIMEOUT = "2s"


def _postgresql_activity_snapshot(stage: str) -> None:
    """Emit bounded lock/session evidence after a PostgreSQL test-DDL failure."""
    if engine.url.get_backend_name() != "postgresql":
        return

    try:
        with engine.connect() as diagnostic_connection:
            with diagnostic_connection.begin():
                diagnostic_connection.exec_driver_sql(
                    f"SET LOCAL statement_timeout = '{_POSTGRESQL_DIAGNOSTIC_STATEMENT_TIMEOUT}'"
                )
                sessions = diagnostic_connection.exec_driver_sql(
                    """
                    SELECT
                        pid,
                        CASE
                            WHEN application_name ~ '^[A-Za-z0-9_.:-]{1,64}
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> pg_backend_pid()
                    ORDER BY xact_start NULLS LAST, pid
                    """
                ).mappings().all()
                locks = diagnostic_connection.exec_driver_sql(
                    """
                    SELECT
                        pid,
                        locktype,
                        mode,
                        granted,
                        relation::regclass::text AS relation
                    FROM pg_locks
                    WHERE database = (
                        SELECT oid FROM pg_database WHERE datname = current_database()
                    )
                    ORDER BY pid, granted, locktype, relation
                    """
                ).mappings().all()

        print(
            f"[postgres-test-ddl-diagnostic] stage={stage} "
            f"sessions={len(sessions)} locks={len(locks)}",
            flush=True,
        )
        for session in sessions:
            print(
                f"[postgres-test-ddl-diagnostic] session={dict(session)!r}",
                flush=True,
            )
        for lock in locks:
            print(
                f"[postgres-test-ddl-diagnostic] lock={dict(lock)!r}",
                flush=True,
            )
    except Exception as diagnostic_error:
        # Diagnostics must never hide the original schema-reset exception.
        print(
            "[postgres-test-ddl-diagnostic] snapshot_unavailable="
            f"{type(diagnostic_error).__name__}",
            flush=True,
        )


def _run_postgresql_schema_ddl(stage: str, operation) -> None:
    """Bound test-only PostgreSQL DDL waits and retain the original failure."""
    try:
        with engine.connect() as connection:
            with connection.begin():
                connection.exec_driver_sql(
                    f"SET LOCAL lock_timeout = '{_POSTGRESQL_DDL_LOCK_TIMEOUT}'"
                )
                operation(connection)
    except Exception:
        _postgresql_activity_snapshot(stage)
        raise


def _reset_postgresql_schema(connection) -> None:
    Base.metadata.drop_all(bind=connection)
    Base.metadata.create_all(bind=connection)


def _drop_postgresql_schema(connection) -> None:
    Base.metadata.drop_all(bind=connection)


@pytest.fixture(autouse=True)
def fresh_db():
    """Drop + recreate tables and re-seed settings before each test.

    PostgreSQL test-only schema DDL has a bounded lock wait. If setup or
    teardown cannot acquire its locks, emit a failure-only snapshot of
    pg_stat_activity and pg_locks before preserving the original exception.
    SQLite retains its existing engine-bound reset path.
    """
    if engine.url.get_backend_name() == "postgresql":
        _run_postgresql_schema_ddl("fresh_db setup", _reset_postgresql_schema)
    else:
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    seed_settings()
    yield

    if engine.url.get_backend_name() == "postgresql":
        _run_postgresql_schema_ddl("fresh_db teardown", _drop_postgresql_schema)
    else:
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client(monkeypatch):
    # The dedicated PostgreSQL CI matrix runs the full HTTP/tenancy suite
    # against isolated, per-test ORM tables built by fresh_db above. It is
    # deliberately NOT an unlicensed PostgreSQL application startup: the
    # production init_db() guard must refuse that configuration. Replace only
    # this test fixture's lifespan schema-initialization callback, not any
    # production setting, route, identity check, or hosted schema verifier.
    if engine.url.get_backend_name() == "postgresql":
        monkeypatch.setattr(main_module, "init_db", lambda: None)
    # Combine #125 PostgreSQL test-only lifespan override with #126 loopback ingress.
    # Neither safeguard changes production code or grants local auth on PostgreSQL.
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def register_user(client, telegram_id="123", username="ben", first_name="Ben"):
    resp = client.post(
        "/register_user",
        json={
            "telegram_user_id": telegram_id,
            "telegram_username": username,
            "first_name": first_name,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def create_signal(client, raw_text):
    resp = client.post(
        "/signals/create",
        json={"raw_text": raw_text},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()

                            THEN application_name
                            ELSE '<redacted>'
                        END AS application_name,
                        state,
                        wait_event_type,
                        wait_event,
                        CASE
                            WHEN xact_start IS NULL THEN NULL
                            ELSE round(
                                extract(epoch FROM clock_timestamp() - xact_start)::numeric,
                                2
                            )
                        END AS transaction_age_seconds,
                        pg_blocking_pids(pid) AS blocking_pids,
                        CASE
                            WHEN upper(substring(query FROM '^[[:space:]]*([[:alpha:]]+)')) IN (
                                'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'MERGE',
                                'WITH', 'ALTER', 'CREATE', 'DROP', 'TRUNCATE',
                                'SET', 'BEGIN', 'COMMIT', 'ROLLBACK', 'CALL',
                                'DO', 'COPY', 'EXPLAIN', 'VACUUM', 'ANALYZE',
                                'REFRESH', 'GRANT', 'REVOKE', 'LOCK', 'SHOW'
                            )
                            THEN upper(substring(query FROM '^[[:space:]]*([[:alpha:]]+)'))
                            ELSE 'OTHER'
                        END AS query_command,
                        md5(query) AS query_fingerprint,
                        char_length(query) AS query_length
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND pid <> pg_backend_pid()
                    ORDER BY xact_start NULLS LAST, pid
                    """
                ).mappings().all()
                locks = diagnostic_connection.exec_driver_sql(
                    """
                    SELECT
                        pid,
                        locktype,
                        mode,
                        granted,
                        relation::regclass::text AS relation
                    FROM pg_locks
                    WHERE database = (
                        SELECT oid FROM pg_database WHERE datname = current_database()
                    )
                    ORDER BY pid, granted, locktype, relation
                    """
                ).mappings().all()

        print(
            f"[postgres-test-ddl-diagnostic] stage={stage} "
            f"sessions={len(sessions)} locks={len(locks)}",
            flush=True,
        )
        for session in sessions:
            print(
                f"[postgres-test-ddl-diagnostic] session={dict(session)!r}",
                flush=True,
            )
        for lock in locks:
            print(
                f"[postgres-test-ddl-diagnostic] lock={dict(lock)!r}",
                flush=True,
            )
    except Exception as diagnostic_error:
        # Diagnostics must never hide the original schema-reset exception.
        print(
            "[postgres-test-ddl-diagnostic] snapshot_unavailable="
            f"{type(diagnostic_error).__name__}",
            flush=True,
        )


def _run_postgresql_schema_ddl(stage: str, operation) -> None:
    """Bound test-only PostgreSQL DDL waits and retain the original failure."""
    try:
        with engine.connect() as connection:
            with connection.begin():
                connection.exec_driver_sql(
                    f"SET LOCAL lock_timeout = '{_POSTGRESQL_DDL_LOCK_TIMEOUT}'"
                )
                operation(connection)
    except Exception:
        _postgresql_activity_snapshot(stage)
        raise


def _reset_postgresql_schema(connection) -> None:
    Base.metadata.drop_all(bind=connection)
    Base.metadata.create_all(bind=connection)


def _drop_postgresql_schema(connection) -> None:
    Base.metadata.drop_all(bind=connection)


@pytest.fixture(autouse=True)
def fresh_db():
    """Drop + recreate tables and re-seed settings before each test.

    PostgreSQL test-only schema DDL has a bounded lock wait. If setup or
    teardown cannot acquire its locks, emit a failure-only snapshot of
    pg_stat_activity and pg_locks before preserving the original exception.
    SQLite retains its existing engine-bound reset path.
    """
    if engine.url.get_backend_name() == "postgresql":
        _run_postgresql_schema_ddl("fresh_db setup", _reset_postgresql_schema)
    else:
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    seed_settings()
    yield

    if engine.url.get_backend_name() == "postgresql":
        _run_postgresql_schema_ddl("fresh_db teardown", _drop_postgresql_schema)
    else:
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client(monkeypatch):
    # The dedicated PostgreSQL CI matrix runs the full HTTP/tenancy suite
    # against isolated, per-test ORM tables built by fresh_db above. It is
    # deliberately NOT an unlicensed PostgreSQL application startup: the
    # production init_db() guard must refuse that configuration. Replace only
    # this test fixture's lifespan schema-initialization callback, not any
    # production setting, route, identity check, or hosted schema verifier.
    if engine.url.get_backend_name() == "postgresql":
        monkeypatch.setattr(main_module, "init_db", lambda: None)
    # Combine #125 PostgreSQL test-only lifespan override with #126 loopback ingress.
    # Neither safeguard changes production code or grants local auth on PostgreSQL.
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def register_user(client, telegram_id="123", username="ben", first_name="Ben"):
    resp = client.post(
        "/register_user",
        json={
            "telegram_user_id": telegram_id,
            "telegram_username": username,
            "first_name": first_name,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def create_signal(client, raw_text):
    resp = client.post(
        "/signals/create",
        json={"raw_text": raw_text},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()
