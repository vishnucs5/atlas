"""Unit tests for durable migration version tracking in PostgresProcessStorage."""

from __future__ import annotations

import hashlib
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from atlas_process.storage import (
    _MIGRATIONS_ADVISORY_LOCK_KEY,
    PostgresProcessStorage,
    StorageError,
)


class _FakeCursor:
    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn
        self._pending_row: tuple[Any, ...] | None = None

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        normalized = " ".join(sql.split())
        if normalized == "SELECT pg_advisory_lock(%s)":
            assert params is not None
            if self._conn.fail_on_lock:
                raise RuntimeError("simulated advisory lock failure")
            self._conn.events.append(("lock", params[0]))
            self._conn.lock_held = True
            self._conn.staged_ops.append(("advisory_lock", normalized, params))
            self._pending_row = None
            return

        if normalized == "SELECT pg_advisory_unlock(%s)":
            assert params is not None
            self._conn.events.append(("unlock", params[0]))
            if self._conn.fail_on_unlock:
                raise ConnectionError(self._conn.unlock_error_message)
            self._conn.lock_held = False
            self._conn.staged_ops.append(("advisory_unlock", normalized, params))
            self._pending_row = (True,)
            return

        if normalized.startswith("CREATE TABLE IF NOT EXISTS atlas_schema_migrations"):
            self._conn.tracking_table_ddl = sql
            self._conn.events.append(("create_tracking", normalized))
            self._conn.staged_ops.append(("create_tracking", normalized, params))
            self._pending_row = None
            return

        if normalized == "SELECT sha256 FROM atlas_schema_migrations WHERE filename = %s":
            assert params is not None
            if self._conn.fail_on_tracking_select:
                raise RuntimeError("simulated tracking query failure")
            filename = params[0]
            sha = self._conn.applied_migrations.get(filename)
            self._pending_row = (sha,) if sha is not None else None
            return

        if normalized == "INSERT INTO atlas_schema_migrations (filename, sha256) VALUES (%s, %s)":
            assert params is not None
            filename, sha = params
            if (
                filename in self._conn.staged_migrations
                or filename in self._conn.applied_migrations
            ):
                raise RuntimeError(f"duplicate key value violates unique constraint: {filename}")
            self._conn.staged_migrations[filename] = sha
            self._conn.staged_ops.append(("insert_tracking", normalized, params))
            self._pending_row = None
            return

        # Migration DDL execution
        if self._conn.fail_on_sql_substring and self._conn.fail_on_sql_substring in sql:
            raise RuntimeError(f"simulated DDL failure for {self._conn.fail_on_sql_substring}")

        self._conn.executed_ddls.append(sql)
        self._conn.events.append(("ddl", sql))
        self._conn.staged_ops.append(("ddl", sql, params))
        self._pending_row = None

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._pending_row


class _FakeConnection:
    def __init__(self) -> None:
        self.tracking_table_ddl: str | None = None
        self.applied_migrations: dict[str, str] = {}
        self.staged_migrations: dict[str, str] = {}
        self.executed_ddls: list[str] = []
        self.events: list[tuple[str, Any]] = []
        self.lock_held: bool = False
        self.staged_ops: list[tuple[str, str, tuple[Any, ...] | None]] = []
        self.committed_batches: list[list[tuple[str, str, tuple[Any, ...] | None]]] = []
        self.rollbacks: int = 0
        self.fail_on_sql_substring: str | None = None
        self.fail_on_lock: bool = False
        self.fail_on_unlock: bool = False
        self.fail_on_tracking_select: bool = False
        self.unlock_error_message: str = "sensitive-dsn-secret-token"

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.applied_migrations.update(self.staged_migrations)
        self.staged_migrations.clear()
        self.committed_batches.append(list(self.staged_ops))
        self.staged_ops.clear()

    def rollback(self) -> None:
        self.staged_migrations.clear()
        self.staged_ops.clear()
        self.rollbacks += 1


class _FakePool:
    def __init__(self) -> None:
        self.conn = _FakeConnection()

    @contextmanager
    def connection(self):
        yield self.conn


def _make_storage(
    migrations_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[PostgresProcessStorage, _FakeConnection]:
    monkeypatch.setenv("ATLAS_MIGRATIONS_DIR", str(migrations_dir))
    storage = PostgresProcessStorage("postgresql://unused/test")
    pool = _FakePool()
    storage._pool = pool
    return storage, pool.conn


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_advisory_lock_key_is_deterministic_signed_bigint() -> None:
    expected = int.from_bytes(
        hashlib.sha256(b"atlas:process:schema_migrations").digest()[:8],
        byteorder="big",
        signed=True,
    )
    assert isinstance(_MIGRATIONS_ADVISORY_LOCK_KEY, int)
    assert -(2**63) <= _MIGRATIONS_ADVISORY_LOCK_KEY <= 2**63 - 1
    assert _MIGRATIONS_ADVISORY_LOCK_KEY == expected


def test_initialize_creates_tracking_table_and_applies_in_sorted_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_001 = "CREATE TABLE first_tbl (id INT);\n"
    sql_002 = "CREATE TABLE second_tbl (id INT);\n"
    (tmp_path / "002_second.sql").write_text(sql_002, encoding="utf-8", newline="\n")
    (tmp_path / "001_first.sql").write_text(sql_001, encoding="utf-8", newline="\n")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    storage.initialize()

    assert conn.tracking_table_ddl is not None
    assert "filename TEXT PRIMARY KEY" in conn.tracking_table_ddl
    assert "sha256 TEXT NOT NULL" in conn.tracking_table_ddl
    assert "applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in conn.tracking_table_ddl

    assert conn.executed_ddls == [sql_001, sql_002]
    assert conn.applied_migrations == {
        "001_first.sql": _sha256(sql_001),
        "002_second.sql": _sha256(sql_002),
    }

    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[1][0] == "create_tracking"
    assert [e[0] for e in conn.events[2:4]] == ["ddl", "ddl"]
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False

    # First batch acquires lock; second creates tracking table; each migration commits atomically; final releases lock.
    assert len(conn.committed_batches) == 5
    assert conn.committed_batches[0][0][0] == "advisory_lock"
    assert conn.committed_batches[0][0][2] == (_MIGRATIONS_ADVISORY_LOCK_KEY,)
    assert conn.committed_batches[1][0][0] == "create_tracking"
    assert [op[0] for op in conn.committed_batches[2]] == ["ddl", "insert_tracking"]
    assert conn.committed_batches[2][1][2] == ("001_first.sql", _sha256(sql_001))
    assert [op[0] for op in conn.committed_batches[3]] == ["ddl", "insert_tracking"]
    assert conn.committed_batches[3][1][2] == ("002_second.sql", _sha256(sql_002))
    assert conn.committed_batches[4][0][0] == "advisory_unlock"
    assert conn.committed_batches[4][0][2] == (_MIGRATIONS_ADVISORY_LOCK_KEY,)


def test_initialize_skips_matching_applied_migrations_on_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_001 = "CREATE TABLE first_tbl (id INT);\n"
    sql_002 = "CREATE TABLE second_tbl (id INT);\n"
    (tmp_path / "001_first.sql").write_text(sql_001, encoding="utf-8", newline="\n")
    (tmp_path / "002_second.sql").write_text(sql_002, encoding="utf-8", newline="\n")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    storage.initialize()

    conn.executed_ddls.clear()
    conn.committed_batches.clear()
    conn.events.clear()

    storage.initialize()

    assert conn.executed_ddls == []
    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[1][0] == "create_tracking"
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False
    # Lock acquisition, idempotent CREATE TABLE IF NOT EXISTS, and lock release commit.
    assert len(conn.committed_batches) == 3
    assert conn.committed_batches[0][0][0] == "advisory_lock"
    assert conn.committed_batches[1][0][0] == "create_tracking"
    assert conn.committed_batches[2][0][0] == "advisory_unlock"


def test_initialize_applies_only_new_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_001 = "CREATE TABLE first_tbl (id INT);\n"
    sql_002 = "CREATE TABLE second_tbl (id INT);\n"
    (tmp_path / "001_first.sql").write_text(sql_001, encoding="utf-8", newline="\n")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    storage.initialize()

    conn.executed_ddls.clear()
    conn.events.clear()
    (tmp_path / "002_second.sql").write_text(sql_002, encoding="utf-8", newline="\n")

    storage.initialize()

    assert conn.executed_ddls == [sql_002]
    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False
    assert conn.applied_migrations == {
        "001_first.sql": _sha256(sql_001),
        "002_second.sql": _sha256(sql_002),
    }


def test_initialize_fails_closed_on_checksum_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_001 = "CREATE TABLE first_tbl (id INT);\n"
    tampered_001 = "CREATE TABLE first_tbl (id BIGINT);\n"
    sql_002 = "CREATE TABLE second_tbl (id INT);\n"
    (tmp_path / "001_first.sql").write_text(original_001, encoding="utf-8", newline="\n")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    storage.initialize()

    conn.executed_ddls.clear()
    conn.events.clear()
    rollbacks_before = conn.rollbacks
    (tmp_path / "001_first.sql").write_text(tampered_001, encoding="utf-8", newline="\n")
    (tmp_path / "002_second.sql").write_text(sql_002, encoding="utf-8", newline="\n")

    with pytest.raises(StorageError, match="001_first.sql"):
        storage.initialize()

    assert conn.executed_ddls == []
    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False
    assert conn.rollbacks == rollbacks_before + 1
    assert conn.applied_migrations == {"001_first.sql": _sha256(original_001)}


def test_initialize_rolls_back_failed_migration_without_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_001 = "CREATE TABLE good_tbl (id INT);\n"
    sql_002 = "CREATE TABLE broken_tbl (id INT);\n"
    (tmp_path / "001_good.sql").write_text(sql_001, encoding="utf-8", newline="\n")
    (tmp_path / "002_broken.sql").write_text(sql_002, encoding="utf-8", newline="\n")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    conn.fail_on_sql_substring = "broken_tbl"

    with pytest.raises(RuntimeError, match="broken_tbl"):
        storage.initialize()

    assert conn.executed_ddls == [sql_001]
    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False
    assert conn.applied_migrations == {"001_good.sql": _sha256(sql_001)}
    assert conn.rollbacks == 1


def test_initialize_unlocks_on_tracking_select_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "001_first.sql").write_text("CREATE TABLE first_tbl (id INT);\n", encoding="utf-8")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    conn.fail_on_tracking_select = True

    with pytest.raises(RuntimeError, match="simulated tracking query failure"):
        storage.initialize()

    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False
    assert conn.rollbacks == 1


def test_initialize_does_not_mask_original_error_when_unlock_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "001_broken.sql").write_text(
        "CREATE TABLE broken_tbl (id INT);\n", encoding="utf-8"
    )

    storage, conn = _make_storage(tmp_path, monkeypatch)
    conn.fail_on_sql_substring = "broken_tbl"
    conn.fail_on_unlock = True

    with caplog.at_level(logging.WARNING, logger="atlas_process.storage"):
        with pytest.raises(RuntimeError, match="broken_tbl"):
            storage.initialize()

    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert any("ConnectionError" in rec.getMessage() for rec in caplog.records)
    assert all(conn.unlock_error_message not in rec.getMessage() for rec in caplog.records)


def test_initialize_logs_warning_when_unlock_fails_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE ok_tbl (id INT);\n", encoding="utf-8")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    conn.fail_on_unlock = True

    with caplog.at_level(logging.WARNING, logger="atlas_process.storage"):
        storage.initialize()

    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert any("ConnectionError" in rec.getMessage() for rec in caplog.records)
    assert all(conn.unlock_error_message not in rec.getMessage() for rec in caplog.records)


def test_initialize_does_not_unlock_when_lock_acquire_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE ok_tbl (id INT);\n", encoding="utf-8")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    conn.fail_on_lock = True

    with pytest.raises(RuntimeError, match="simulated advisory lock failure"):
        storage.initialize()

    assert conn.events == []
    assert conn.executed_ddls == []
    assert conn.lock_held is False


def test_initialize_normalizes_crlf_and_lf_checksums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_lf = "CREATE TABLE eol_tbl (\n    id INT\n);\n"
    sql_crlf = sql_lf.replace("\n", "\r\n")
    migration_file = tmp_path / "001_eol.sql"
    migration_file.write_bytes(sql_lf.encode("utf-8"))

    storage, conn = _make_storage(tmp_path, monkeypatch)
    storage.initialize()

    conn.executed_ddls.clear()
    conn.events.clear()
    migration_file.write_bytes(sql_crlf.encode("utf-8"))

    storage.initialize()

    assert conn.executed_ddls == []
    assert conn.events[0] == ("lock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.events[-1] == ("unlock", _MIGRATIONS_ADVISORY_LOCK_KEY)
    assert conn.lock_held is False
    assert conn.applied_migrations == {"001_eol.sql": _sha256(sql_lf)}
