"""Authentication and Role-Based Access Control (RBAC) for the ATLAS REST API."""

import hashlib
import hmac
import logging
import os
import threading
import time
from enum import StrEnum
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Query, status
from pydantic import BaseModel

logger = logging.getLogger("atlas.api.auth")


class Role(StrEnum):
    """User and service identity roles governing ATLAS API operations."""

    ADMIN = "admin"
    OPERATOR = "operator"
    WORKER = "worker"
    VIEWER = "viewer"


class AuthenticatedUser(BaseModel):
    """Authenticated API client profile."""

    role: Role
    token_preview: str
    user_id: str


def _configured_api_key(name: str, development_default: str) -> str:
    """Load an API key, refusing unsafe implicit credentials in production."""
    value = os.getenv(name)
    if value:
        return value
    if os.getenv("ATLAS_ENV", "development").lower() == "production":
        raise RuntimeError(f"{name} must be set when ATLAS_ENV=production.")
    return development_default


# Configurable API keys per role. Production must always provide unique secrets.
DEFAULT_KEYS = {
    Role.ADMIN: _configured_api_key("ATLAS_API_KEY_ADMIN", "admin-key"),
    Role.OPERATOR: _configured_api_key("ATLAS_API_KEY_OPERATOR", "operator-key"),
    Role.WORKER: _configured_api_key("ATLAS_API_KEY_WORKER", "worker-key"),
    Role.VIEWER: _configured_api_key("ATLAS_API_KEY_VIEWER", "viewer-key"),
}

# Role permission hierarchy mapping: which roles are satisfied by a given user role
ROLE_PERMISSIONS: dict[Role, set[Role]] = {
    Role.ADMIN: {Role.ADMIN, Role.OPERATOR, Role.WORKER, Role.VIEWER},
    Role.OPERATOR: {Role.OPERATOR, Role.VIEWER},
    Role.WORKER: {Role.WORKER, Role.VIEWER},
    Role.VIEWER: {Role.VIEWER},
}

# Token revocation and expiration registry (shared PostgreSQL when configured, in-memory fallback otherwise)
_REGISTRY_LOCK = threading.RLock()
_REVOKED_TOKENS: set[str] = set()
_TOKEN_EXPIRATIONS: dict[str, float] = {}
_TOKEN_POOL: Any = None
_TOKEN_POOL_URL: str | None = None

_TOKEN_REGISTRY_DDL = """
CREATE TABLE IF NOT EXISTS api_token_registry (
    token_hash VARCHAR(64) PRIMARY KEY,
    revoked BOOLEAN NOT NULL DEFAULT FALSE,
    expires_at DOUBLE PRECISION,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def _is_postgres_url(value: str | None) -> bool:
    return bool(value and value.startswith(("postgresql://", "postgres://")))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def configure_token_registry(postgres_url: str | None = None) -> None:
    """Configure shared PostgreSQL persistence for token revocation and expiry."""
    global _TOKEN_POOL, _TOKEN_POOL_URL
    with _REGISTRY_LOCK:
        target = postgres_url if _is_postgres_url(postgres_url) else None
        if target == _TOKEN_POOL_URL and (_TOKEN_POOL is not None or target is None):
            return

        if _TOKEN_POOL is not None:
            try:
                _TOKEN_POOL.close()
            except Exception as exc:
                logger.warning(
                    "Failed to close previous token registry pool",
                    extra={"error_type": type(exc).__name__},
                )
            _TOKEN_POOL = None
            _TOKEN_POOL_URL = None

        if target is None:
            return

        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(target, min_size=1, max_size=5, open=True)
        try:
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(_TOKEN_REGISTRY_DDL)
                conn.commit()
        except Exception:
            pool.close()
            raise

        _TOKEN_POOL = pool
        _TOKEN_POOL_URL = target


def close_token_registry() -> None:
    """Close any open PostgreSQL connection pool for the token registry."""
    configure_token_registry(None)


def _get_token_pool() -> Any:
    """Return active PostgreSQL pool, initializing lazily from ATLAS_DATABASE_URL when set."""
    with _REGISTRY_LOCK:
        env_url = os.getenv("ATLAS_DATABASE_URL")
        if _TOKEN_POOL is None and _is_postgres_url(env_url):
            configure_token_registry(env_url)
        elif _TOKEN_POOL is not None and _is_postgres_url(env_url) and env_url != _TOKEN_POOL_URL:
            configure_token_registry(env_url)
        return _TOKEN_POOL


def revoke_token(token: str) -> None:
    """Revoke an active API token (persisted to PostgreSQL when configured)."""
    clean = token.strip()
    with _REGISTRY_LOCK:
        pool = _get_token_pool()
        if pool is not None:
            token_hash = _hash_token(clean)
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO api_token_registry (token_hash, revoked, updated_at)
                        VALUES (%s, TRUE, NOW())
                        ON CONFLICT (token_hash) DO UPDATE SET
                            revoked = TRUE,
                            updated_at = NOW();
                        """,
                        (token_hash,),
                    )
                conn.commit()
            return
        _REVOKED_TOKENS.add(clean)


def is_token_revoked(token: str) -> bool:
    """Check if an API token has been explicitly revoked."""
    clean = token.strip()
    with _REGISTRY_LOCK:
        pool = _get_token_pool()
        if pool is not None:
            token_hash = _hash_token(clean)
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT revoked FROM api_token_registry WHERE token_hash = %s;",
                        (token_hash,),
                    )
                    row = cur.fetchone()
                    return bool(row and row[0])
        return clean in _REVOKED_TOKENS


def set_token_expiry(token: str, expires_at: float) -> None:
    """Set an explicit UNIX epoch expiration timestamp for a token."""
    clean = token.strip()
    with _REGISTRY_LOCK:
        pool = _get_token_pool()
        if pool is not None:
            token_hash = _hash_token(clean)
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO api_token_registry (token_hash, expires_at, updated_at)
                        VALUES (%s, %s, NOW())
                        ON CONFLICT (token_hash) DO UPDATE SET
                            expires_at = EXCLUDED.expires_at,
                            updated_at = NOW();
                        """,
                        (token_hash, float(expires_at)),
                    )
                conn.commit()
            return
        _TOKEN_EXPIRATIONS[clean] = expires_at


def get_token_expiry(token: str) -> float | None:
    """Return the configured UNIX epoch expiration timestamp for a token, if any."""
    clean = token.strip()
    with _REGISTRY_LOCK:
        pool = _get_token_pool()
        if pool is not None:
            token_hash = _hash_token(clean)
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT expires_at FROM api_token_registry WHERE token_hash = %s;",
                        (token_hash,),
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        return float(row[0])
                    return None
        return _TOKEN_EXPIRATIONS.get(clean)


def reset_token_registry() -> None:
    """Reset the token revocation and expiration registries (for testing)."""
    with _REGISTRY_LOCK:
        _REVOKED_TOKENS.clear()
        _TOKEN_EXPIRATIONS.clear()
        if _TOKEN_POOL is not None:
            try:
                with _TOKEN_POOL.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("DELETE FROM api_token_registry;")
                    conn.commit()
            except Exception as exc:
                logger.warning(
                    "Failed to clear PostgreSQL token registry during reset",
                    extra={"error_type": type(exc).__name__},
                )
            close_token_registry()


def _extract_token(
    authorization: str | None = None,
    x_api_key: str | None = None,
    api_key_query: str | None = None,
) -> str | None:
    """Extract API key from Bearer header, X-API-Key header, or query parameter."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if api_key_query and api_key_query.strip():
        return api_key_query.strip()
    return None


def get_current_user(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    api_key: Annotated[str | None, Query(alias="api_key")] = None,
) -> AuthenticatedUser:
    """Validate API token and resolve client role using constant-time comparison."""
    token = _extract_token(authorization, x_api_key, api_key)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials required (Bearer token or X-API-Key).",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if is_token_revoked(token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key or token has been revoked.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    expires_at = get_token_expiry(token)
    if expires_at is not None and time.time() > expires_at:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key or token has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Constant-time comparison against configured keys to defeat timing side-channel attacks
    token_bytes = token.encode("utf-8")
    matched_role: Role | None = None
    for role, key in DEFAULT_KEYS.items():
        key_bytes = key.encode("utf-8")
        if hmac.compare_digest(token_bytes, key_bytes):
            matched_role = role
            break

    if matched_role is not None:
        user_hash = hashlib.sha256(token_bytes).hexdigest()[:8]
        user_id = f"user_{matched_role.value}_{user_hash}"
        return AuthenticatedUser(
            role=matched_role,
            token_preview=token[:4] + "***",
            user_id=user_id,
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid API key or token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_role(*allowed_roles: Role):
    """FastAPI dependency factory enforcing RBAC permission boundaries."""

    def dependency(
        current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    ) -> AuthenticatedUser:
        user_permissions = ROLE_PERMISSIONS.get(current_user.role, set())
        if not any(req in user_permissions for req in allowed_roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: Role '{current_user.role.value}' does not have sufficient privileges.",
            )
        return current_user

    return dependency
