"""Unit tests for durable migration version tracking in PostgresProcessStorage."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from atlas_process.storage import PostgresProcessStorage, StorageError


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
        if normalized.startswith("CREATE TABLE IF NOT EXISTS atlas_schema_migrations"):
            self._conn.tracking_table_ddl = sql
            self._conn.staged_ops.append(("create_tracking", normalized, params))
            self._pending_row = None
            return

        if normalized == "SELECT sha256 FROM atlas_schema_migrations WHERE filename = %s":
            assert params is not None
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
        self.staged_ops: list[tuple[str, str, tuple[Any, ...] | None]] = []
        self.committed_batches: list[list[tuple[str, str, tuple[Any, ...] | None]]] = []
        self.rollbacks: int = 0
        self.fail_on_sql_substring: str | None = None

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

    # First batch creates tracking table; each subsequent batch executes DDL + tracking insert atomically.
    assert len(conn.committed_batches) == 3
    assert conn.committed_batches[0][0][0] == "create_tracking"
    assert [op[0] for op in conn.committed_batches[1]] == ["ddl", "insert_tracking"]
    assert conn.committed_batches[1][1][2] == ("001_first.sql", _sha256(sql_001))
    assert [op[0] for op in conn.committed_batches[2]] == ["ddl", "insert_tracking"]
    assert conn.committed_batches[2][1][2] == ("002_second.sql", _sha256(sql_002))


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

    storage.initialize()

    assert conn.executed_ddls == []
    # Only the idempotent CREATE TABLE IF NOT EXISTS tracking table statement commits.
    assert len(conn.committed_batches) == 1
    assert conn.committed_batches[0][0][0] == "create_tracking"


def test_initialize_applies_only_new_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql_001 = "CREATE TABLE first_tbl (id INT);\n"
    sql_002 = "CREATE TABLE second_tbl (id INT);\n"
    (tmp_path / "001_first.sql").write_text(sql_001, encoding="utf-8", newline="\n")

    storage, conn = _make_storage(tmp_path, monkeypatch)
    storage.initialize()

    conn.executed_ddls.clear()
    (tmp_path / "002_second.sql").write_text(sql_002, encoding="utf-8", newline="\n")

    storage.initialize()

    assert conn.executed_ddls == [sql_002]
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
    rollbacks_before = conn.rollbacks
    (tmp_path / "001_first.sql").write_text(tampered_001, encoding="utf-8", newline="\n")
    (tmp_path / "002_second.sql").write_text(sql_002, encoding="utf-8", newline="\n")

    with pytest.raises(StorageError, match="001_first.sql"):
        storage.initialize()

    assert conn.executed_ddls == []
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
    assert conn.applied_migrations == {"001_good.sql": _sha256(sql_001)}
    assert conn.rollbacks == 1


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
    migration_file.write_bytes(sql_crlf.encode("utf-8"))

    storage.initialize()

    assert conn.executed_ddls == []
    assert conn.applied_migrations == {"001_eol.sql": _sha256(sql_lf)}
