"""Unit tests for bounded PostgreSQL test-fixture diagnostics."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from . import conftest as fixture_helpers


class _BackendURL:
    def __init__(self, backend: str):
        self.backend = backend

    def get_backend_name(self) -> str:
        return self.backend


class _FakeResult:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def mappings(self):
        return self

    def all(self):
        return self.rows


class _FakeConnection:
    def __init__(self, sessions=(), locks=()):
        self.sessions = list(sessions)
        self.locks = list(locks)
        self.statements: list[str] = []

    @contextmanager
    def begin(self):
        yield self

    def exec_driver_sql(self, statement: str):
        self.statements.append(statement)
        if "FROM pg_stat_activity" in statement:
            return _FakeResult(self.sessions)
        if "FROM pg_locks" in statement:
            return _FakeResult(self.locks)
        return _FakeResult()


class _FakeEngine:
    def __init__(self, backend: str, connection: _FakeConnection):
        self.url = _BackendURL(backend)
        self.connection = connection
        self.connect_calls = 0

    @contextmanager
    def connect(self):
        self.connect_calls += 1
        yield self.connection


def test_postgresql_schema_ddl_uses_bounded_lock_timeout_and_same_connection(
    monkeypatch,
):
    connection = _FakeConnection()
    engine = _FakeEngine("postgresql", connection)
    snapshots = []
    operation_connections = []

    monkeypatch.setattr(fixture_helpers, "engine", engine)
    monkeypatch.setattr(
        fixture_helpers,
        "_postgresql_activity_snapshot",
        snapshots.append,
    )

    fixture_helpers._run_postgresql_schema_ddl(
        "fresh_db setup", operation_connections.append
    )

    assert engine.connect_calls == 1
    assert operation_connections == [connection]
    assert connection.statements == ["SET LOCAL lock_timeout = '5s'"]
    assert snapshots == []


def test_postgresql_schema_ddl_snapshots_failure_and_preserves_original_exception(
    monkeypatch,
):
    connection = _FakeConnection()
    engine = _FakeEngine("postgresql", connection)
    snapshots = []
    original_error = RuntimeError("synthetic schema DDL failure")

    def fail(_connection):
        raise original_error

    monkeypatch.setattr(fixture_helpers, "engine", engine)
    monkeypatch.setattr(
        fixture_helpers,
        "_postgresql_activity_snapshot",
        snapshots.append,
    )

    with pytest.raises(RuntimeError) as caught:
        fixture_helpers._run_postgresql_schema_ddl("fresh_db teardown", fail)

    assert caught.value is original_error
    assert snapshots == ["fresh_db teardown"]
    assert connection.statements == ["SET LOCAL lock_timeout = '5s'"]


def test_postgresql_activity_snapshot_is_bounded_and_reports_lock_evidence(
    monkeypatch, capsys,
):
    connection = _FakeConnection(
        sessions=[
            {
                "pid": 101,
                "application_name": "pytest",
                "state": "active",
                "wait_event_type": "Lock",
                "wait_event": "relation",
                "transaction_age_seconds": 1.25,
                "blocking_pids": [202],
                "query_command": "SELECT",
                "query_length": 23,
            },
            {
                "pid": 303,
                "application_name": "ci-secret-token-abc123",
                "state": "idle",
                "wait_event_type": None,
                "wait_event": None,
                "transaction_age_seconds": None,
                "blocking_pids": [],
                "query_command": "SELECT",
                "query_length": 17,
            },
        ],
        locks=[
            {
                "pid": 101,
                "locktype": "relation",
                "mode": "AccessExclusiveLock",
                "granted": False,
                "relation": "public.synthetic_table",
            }
        ],
    )
    engine = _FakeEngine("postgresql", connection)
    monkeypatch.setattr(fixture_helpers, "engine", engine)

    fixture_helpers._postgresql_activity_snapshot("fresh_db setup")

    assert connection.statements[0] == (
        "SET LOCAL statement_timeout = '2s'"
    )
    assert "FROM pg_stat_activity" in connection.statements[1]
    assert "pg_blocking_pids(pid)" in connection.statements[1]
    assert "AS query_command" in connection.statements[1]
    assert "md5(query)" not in connection.statements[1]
    assert "query_fingerprint" not in connection.statements[1]
    assert "char_length(query) AS query_length" in connection.statements[1]
    assert "application_name IN ('pytest', 'psycopg', 'psycopg2')" in connection.statements[1]
    assert "application_name ~" not in connection.statements[1]
    assert "regexp_replace" not in connection.statements[1]
    assert "AS query\n                    FROM pg_stat_activity" not in connection.statements[1]
    assert "FROM pg_locks" in connection.statements[2]

    output = capsys.readouterr().out
    assert "stage=fresh_db setup sessions=2 locks=1" in output
    assert "blocking_pids': [202]" in output
    assert "AccessExclusiveLock" in output
    assert "'application_name': 'pytest'" in output
    assert "'application_name': '<redacted>'" in output
    assert "ci-secret-token-abc123" not in output
    assert "query_fingerprint" not in output


def test_postgresql_activity_snapshot_failure_is_non_fatal_and_redacts_error_details(
    monkeypatch, capsys
):
    class BrokenEngine:
        url = _BackendURL("postgresql")

        def connect(self):
            raise RuntimeError("postgresql://synthetic-user:synthetic-secret@db.invalid/test")

    monkeypatch.setattr(fixture_helpers, "engine", BrokenEngine())

    fixture_helpers._postgresql_activity_snapshot("fresh_db setup")

    output = capsys.readouterr().out
    assert "snapshot_unavailable=RuntimeError" in output
    assert "postgresql://synthetic-user:synthetic-secret@db.invalid/test" not in output
    assert "synthetic-secret" not in output
    assert "db.invalid" not in output


def test_sqlite_activity_snapshot_is_a_noop(monkeypatch):
    connection = _FakeConnection()
    engine = _FakeEngine("sqlite", connection)
    monkeypatch.setattr(fixture_helpers, "engine", engine)

    fixture_helpers._postgresql_activity_snapshot("fresh_db setup")

    assert engine.connect_calls == 0
    assert connection.statements == []
