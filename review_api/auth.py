import secrets

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from config import get_settings
from review_api.principal import AuthPrincipal
from review_api.session import COOKIE_NAME, SessionError, decode_session
from review_api.session_revocation import is_revoked

_bearer_scheme = HTTPBearer(auto_error=False)


def require_api_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> AuthPrincipal:
    """Accept a session cookie (browser) or a bearer token (CLI/workers).

    Session identity is the reviewer recorded at login. Bearer callers are
    attributed as `service-account` so the client cannot spoof reviewer.

    A valid session cookie wins when both are sent. A bad cookie (malformed,
    expired or revoked) does not block a request that also carries a valid
    bearer token: a CLI caller sharing a browser cookie jar would otherwise
    get a 401 despite holding working credentials. Without a valid bearer
    token, the cookie's own error is returned.
    """
    cookie_error: str | None = None
    cookie = request.cookies.get(COOKIE_NAME)
    if cookie:
        try:
            reviewer, signature, _exp = decode_session(cookie)
        except SessionError:
            cookie_error = "invalid or expired session"
        else:
            if is_revoked(signature):
                cookie_error = "session has been revoked"
            else:
                return AuthPrincipal(reviewer=reviewer, via="session")

    settings = get_settings()
    if credentials is not None and secrets.compare_digest(
        credentials.credentials, settings.review_api_token
    ):
        return AuthPrincipal(reviewer="service-account", via="bearer")

    if cookie_error is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=cookie_error)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="missing or invalid credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
