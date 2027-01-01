"""Unit tests for multi-replica HA backend resolution and production fail-closed guards."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from atlas_api.auth import (
    _hash_token,
    get_token_expiry,
    is_token_revoked,
    reset_token_registry,
    revoke_token,
    set_token_expiry,
)
from atlas_api.routes.enterprise import _resolve_enterprise_backend
from atlas_api.routes.federation import _resolve_federation_backend
from atlas_federation.storage import FederationMeshStorage


def test_federation_backend_prefers_postgres_and_fails_closed_in_prod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ATLAS_FEDERATION_DB_PATH", raising=False)
    monkeypatch.setenv("ATLAS_ENV", "production")
    monkeypatch.setenv("ATLAS_DATABASE_URL", "postgresql://atlas:secret@db:5432/atlas")

    db_path, pg_url = _resolve_federation_backend(SimpleNamespace())
    assert db_path == ":memory:"
    assert pg_url == "postgresql://atlas:secret@db:5432/atlas"

    # Production without PostgreSQL URL fails closed.
    monkeypatch.delenv("ATLAS_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="PostgreSQL URL"):
        _resolve_federation_backend(SimpleNamespace())


def test_enterprise_backend_prefers_postgres_and_fails_closed_in_prod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ATLAS_ENTERPRISE_DB_PATH", raising=False)
    monkeypatch.setenv("ATLAS_ENV", "production")
    monkeypatch.setenv("ATLAS_DATABASE_URL", "postgres://atlas:secret@db:5432/atlas")

    db_path, pg_url = _resolve_enterprise_backend(SimpleNamespace())
    assert db_path == ":memory:"
    assert pg_url == "postgres://atlas:secret@db:5432/atlas"

    monkeypatch.setenv("ATLAS_DATABASE_URL", "sqlite:///local.db")
    with pytest.raises(RuntimeError, match="PostgreSQL URL"):
        _resolve_enterprise_backend(SimpleNamespace())


def test_federation_storage_rejects_invalid_postgres_scheme() -> None:
    with pytest.raises(ValueError, match="postgresql://"):
        FederationMeshStorage(postgres_url="mysql://user:pass@host/db")


def test_token_hash_never_matches_plaintext_and_registry_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ATLAS_DATABASE_URL", raising=False)
    reset_token_registry()
    try:
        raw = "super-secret-operator-token"
        digest = _hash_token(raw)
        assert raw not in digest
        assert len(digest) == 64

        assert is_token_revoked(raw) is False
        revoke_token(raw)
        assert is_token_revoked(raw) is True

        set_token_expiry(raw, 123456.78)
        assert get_token_expiry(raw) == pytest.approx(123456.78)
    finally:
        reset_token_registry()
