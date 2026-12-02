import hashlib
import hmac
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from src.config import settings

buyer_security = HTTPBearer(auto_error=False)
BUYER_AUDIENCE = "b2c"
REFRESH_AUDIENCE = "b2c-refresh"
REFRESH_LIFETIME = timedelta(days=30)


def buyer_unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "code": "UNAUTHORIZED",
            "message": "Invalid credentials or authentication required",
        },
    )


def read_buyer_access_token(token: str) -> uuid.UUID:
    claims = jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=[settings.jwt_algorithm],
        audience=BUYER_AUDIENCE,
    )
    return uuid.UUID(claims["sub"])


def require_buyer_id(
    credentials: HTTPAuthorizationCredentials | None = Depends(buyer_security),
) -> uuid.UUID:
    if credentials is None:
        raise buyer_unauthorized()
    try:
        return read_buyer_access_token(credentials.credentials)
    except (JWTError, KeyError, ValueError) as exc:
        raise buyer_unauthorized() from exc


def _refresh_secret() -> bytes:
    return hmac.digest(settings.jwt_secret.encode(), b"b2c-refresh-token", "sha256")


def issue_buyer_tokens(user_id: uuid.UUID) -> tuple[str, str, int]:
    now = datetime.now(UTC)
    lifetime = timedelta(minutes=settings.jwt_expires_minutes)
    claims = {"sub": str(user_id), "iat": now}
    access = jwt.encode(
        claims | {"aud": BUYER_AUDIENCE, "exp": now + lifetime},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    refresh = jwt.encode(
        claims | {"aud": REFRESH_AUDIENCE, "exp": now + REFRESH_LIFETIME, "jti": str(uuid.uuid4())},
        _refresh_secret(),
        algorithm="HS256",
    )
    return access, refresh, int(lifetime.total_seconds())


def read_buyer_refresh_token(token: str) -> uuid.UUID:
    claims = jwt.decode(
        token,
        _refresh_secret(),
        algorithms=["HS256"],
        audience=REFRESH_AUDIENCE,
        options={"require_exp": True, "require_aud": True, "require_sub": True},
    )
    return uuid.UUID(claims["sub"])


def buyer_password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024**2)
