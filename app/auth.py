"""Service-token auth, following ai-voice-agent's tool-auth.js: fail closed."""

import secrets

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_session

_bearer = HTTPBearer(auto_error=False)


def _check(credentials: HTTPAuthorizationCredentials | None, expected: str) -> None:
    if not expected:
        raise HTTPException(503, "service auth not configured")
    if credentials is None or not secrets.compare_digest(credentials.credentials.encode(), expected.encode()):
        raise HTTPException(401, "invalid or missing token")


def require_service_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> None:
    _check(credentials, settings.service_token)


def require_agent_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    settings: Settings = Depends(get_settings),
) -> None:
    _check(credentials, settings.agent_token)


def get_api_session(session: Session = Depends(get_session)) -> Session:
    session.info["actor"] = "service"
    return session


def get_agent_session(session: Session = Depends(get_session)) -> Session:
    session.info["actor"] = "voice-agent"
    return session
