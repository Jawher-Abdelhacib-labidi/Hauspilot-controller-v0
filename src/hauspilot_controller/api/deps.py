"""Request dependencies: runtime access and the authorisation seam (decision D6 is OPEN).

``Authenticator`` is a PLACEHOLDER: ``disabled`` (development only, refused in production) or
static bearer tokens mapped to a subject and roles. Replace it when D6 is decided; the rest of
the code only sees a ``Principal``.
"""
from __future__ import annotations

import hmac
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request

from ..domain.auth import DEV_PRINCIPAL, Permission, Principal
from ..runtime import Runtime


class AuthError(Exception):
    pass


class Authenticator:
    def __init__(self, mode: str, tokens: dict[str, tuple[str, frozenset[str]]] | None = None):
        self.mode = mode
        self._tokens = tokens or {}

    @classmethod
    def from_settings(cls, settings) -> Authenticator:  # noqa: ANN001 - avoids a config import cycle
        tokens = {tok: (v.subject, frozenset(v.roles)) for tok, v in settings.auth_static_tokens.items()}
        return cls(settings.auth_mode, tokens)

    def authenticate(self, authorization: str | None) -> Principal:
        if self.mode == "disabled":
            return DEV_PRINCIPAL
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AuthError("missing bearer token")
        return self.authenticate_token(authorization[7:].strip())

    def authenticate_token(self, token: str | None) -> Principal:
        if self.mode == "disabled":
            return DEV_PRINCIPAL
        for known, (subject, roles) in self._tokens.items():
            if token and hmac.compare_digest(known.encode(), token.encode()):
                return Principal(subject, roles)
        raise AuthError("invalid token")


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


def authenticated(request: Request) -> Principal:
    """Any valid principal. Security routes use this so that the Security Engine itself can
    deny *and record* an unauthorised arm/disarm (test T12)."""
    try:
        return request.app.state.authenticator.authenticate(request.headers.get("authorization"))
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc),
                            headers={"WWW-Authenticate": "Bearer"}) from exc


def require(permission: Permission) -> Callable[..., Principal]:
    def dependency(principal: Principal = Depends(authenticated)) -> Principal:
        if not principal.can(permission):
            raise HTTPException(status_code=403, detail=f"missing permission {permission.value}")
        return principal

    return dependency
