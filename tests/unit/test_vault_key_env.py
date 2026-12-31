"""Unit tests for IntegrationSecretStore vault key environment resolution."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from atlas_enterprise.integrations import EnterpriseIntegrationError, IntegrationSecretStore
from cryptography.fernet import Fernet, InvalidToken


class _InMemoryVaultStorage:
    def __init__(self) -> None:
        self._rows: dict[str, tuple[str, str]] = {}

    def save_vault_secret(self, secret_id: str, org_id: str, enc_data: str) -> None:
        self._rows[secret_id] = (org_id, enc_data)

    def get_vault_secret(self, secret_id: str) -> tuple[str, str] | None:
        return self._rows.get(secret_id)


def test_uses_encryption_key_env_var_for_persistence(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("ATLAS_VAULT_ENCRYPTION_KEY", key)
    monkeypatch.delenv("ATLAS_VAULT_MASTER_KEY", raising=False)

    backend = _InMemoryVaultStorage()
    with caplog.at_level(logging.WARNING, logger="atlas.enterprise.integrations"):
        store1 = IntegrationSecretStore(storage=backend)
        secret_id = store1.store_secret("org_1", {"api_key": "super-secret-value"})

        store2 = IntegrationSecretStore(storage=backend)
        assert store2.get_secret("org_1", secret_id) == {"api_key": "super-secret-value"}

    assert caplog.records == []
    assert key not in caplog.text


def test_falls_back_to_legacy_master_key_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    legacy_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.delenv("ATLAS_VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("ATLAS_VAULT_MASTER_KEY", legacy_key)

    backend = _InMemoryVaultStorage()
    with caplog.at_level(logging.WARNING, logger="atlas.enterprise.integrations"):
        store1 = IntegrationSecretStore(storage=backend)
        secret_id = store1.store_secret("org_1", {"token": "legacy-secret"})
        store2 = IntegrationSecretStore(storage=backend)
        assert store2.get_secret("org_1", secret_id) == {"token": "legacy-secret"}

    assert any("ATLAS_VAULT_MASTER_KEY" in rec.message for rec in caplog.records)
    assert any("ATLAS_VAULT_ENCRYPTION_KEY" in rec.message for rec in caplog.records)
    assert legacy_key not in caplog.text


def test_encryption_key_takes_precedence_over_master_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    primary_key = Fernet.generate_key().decode("utf-8")
    legacy_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("ATLAS_VAULT_ENCRYPTION_KEY", primary_key)
    monkeypatch.setenv("ATLAS_VAULT_MASTER_KEY", legacy_key)

    backend = _InMemoryVaultStorage()
    with caplog.at_level(logging.WARNING, logger="atlas.enterprise.integrations"):
        store = IntegrationSecretStore(storage=backend)
        secret_id = store.store_secret("org_1", {"token": "primary-wins"})

    assert caplog.records == []
    assert primary_key not in caplog.text
    assert legacy_key not in caplog.text

    # Reading with only primary key succeeds.
    monkeypatch.delenv("ATLAS_VAULT_MASTER_KEY", raising=False)
    assert IntegrationSecretStore(storage=backend).get_secret("org_1", secret_id) == {
        "token": "primary-wins"
    }

    # Reading with only legacy key fails to decrypt.
    monkeypatch.delenv("ATLAS_VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("ATLAS_VAULT_MASTER_KEY", legacy_key)
    with pytest.raises(InvalidToken):
        IntegrationSecretStore(storage=backend).get_secret("org_1", secret_id)


def test_blank_encryption_key_falls_back_to_master_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    legacy_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("ATLAS_VAULT_ENCRYPTION_KEY", "   ")
    monkeypatch.setenv("ATLAS_VAULT_MASTER_KEY", legacy_key)

    backend = _InMemoryVaultStorage()
    with caplog.at_level(logging.WARNING, logger="atlas.enterprise.integrations"):
        store = IntegrationSecretStore(storage=backend)
        secret_id = store.store_secret("org_1", {"token": "fallback-ok"})

    assert IntegrationSecretStore(storage=backend).get_secret("org_1", secret_id) == {
        "token": "fallback-ok"
    }
    assert any("deprecated" in rec.message.lower() for rec in caplog.records)
    assert legacy_key not in caplog.text


def test_ephemeral_key_warns_without_exposing_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("ATLAS_VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("ATLAS_VAULT_MASTER_KEY", raising=False)

    with caplog.at_level(logging.WARNING, logger="atlas.enterprise.integrations"):
        store = IntegrationSecretStore()

    assert any("ephemeral" in rec.message.lower() for rec in caplog.records)
    secret_id = store.store_secret("org_1", {"k": "v"})
    assert store.get_secret("org_1", secret_id) == {"k": "v"}


@pytest.mark.parametrize(
    ("env_name", "bad_value"),
    [
        ("ATLAS_VAULT_ENCRYPTION_KEY", "not-a-valid-fernet-key-leak-check"),
        ("ATLAS_VAULT_MASTER_KEY", "another-bad-fernet-key-leak-check"),
    ],
)
def test_invalid_env_key_raises_without_leaking_material(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env_name: str,
    bad_value: str,
) -> None:
    monkeypatch.delenv("ATLAS_VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("ATLAS_VAULT_MASTER_KEY", raising=False)
    monkeypatch.setenv(env_name, bad_value)

    with caplog.at_level(logging.DEBUG, logger="atlas.enterprise.integrations"):
        with pytest.raises(EnterpriseIntegrationError) as exc_info:
            IntegrationSecretStore()

    err_msg = str(exc_info.value)
    assert env_name in err_msg
    assert bad_value not in err_msg
    assert bad_value not in caplog.text
    assert exc_info.value.__cause__ is None


def test_invalid_master_key_arg_raises_without_leaking_material(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ATLAS_VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("ATLAS_VAULT_MASTER_KEY", raising=False)
    bad_key = b"raw-invalid-arg-key-material"

    with pytest.raises(EnterpriseIntegrationError) as exc_info:
        IntegrationSecretStore(master_key=bad_key)

    err_msg = str(exc_info.value)
    assert "master_key" in err_msg
    assert bad_key.decode("utf-8") not in err_msg
    assert exc_info.value.__cause__ is None


def test_explicit_master_key_arg_used_when_env_unset(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("ATLAS_VAULT_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("ATLAS_VAULT_MASTER_KEY", raising=False)
    key = Fernet.generate_key()
    backend: Any = _InMemoryVaultStorage()

    with caplog.at_level(logging.WARNING, logger="atlas.enterprise.integrations"):
        store1 = IntegrationSecretStore(master_key=key, storage=backend)
        secret_id = store1.store_secret("org_1", {"token": "arg-secret"})
        store2 = IntegrationSecretStore(master_key=key, storage=backend)
        assert store2.get_secret("org_1", secret_id) == {"token": "arg-secret"}

    assert caplog.records == []
