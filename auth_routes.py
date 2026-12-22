"""Authentication routes using access tokens (JWT) + rotating refresh tokens.

- Access token: short-lived JWT sent as ``Authorization: Bearer <token>``.
- Refresh token: long-lived random token stored hashed in the database and sent
  in an HttpOnly cookie scoped to ``/api/auth`` (also accepted in JSON bodies
  for API/mobile clients). Every refresh rotates the token.
"""

import os

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

import agent_store
import auth_service
import rate_limit

router = APIRouter(prefix="/api/auth")
REFRESH_COOKIE = "orbitly_refresh"
REFRESH_COOKIE_PATH = "/api/auth"

_secret_cache = None
_private_key_cache = None
_public_jwk_cache = None


class RegisterRequest(BaseModel):
    name: str = Field(..., max_length=120)
    email: str = Field(..., max_length=255)
    password: str | None = Field(default=None, max_length=300)
    password_enc: str | None = Field(default=None, max_length=4000)
    accept_privacy: bool = False


class LoginRequest(BaseModel):
    email: str = Field(..., max_length=255)
    password: str | None = Field(default=None, max_length=300)
    password_enc: str | None = Field(default=None, max_length=4000)


class RefreshRequest(BaseModel):
    refresh_token: str | None = None


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


class DeleteAccountRequest(BaseModel):
    password: str | None = Field(default=None, max_length=300)
    password_enc: str | None = Field(default=None, max_length=4000)


class ChangePasswordRequest(BaseModel):
    current_password: str | None = Field(default=None, max_length=300)
    current_password_enc: str | None = Field(default=None, max_length=4000)
    new_password: str | None = Field(default=None, max_length=300)
    new_password_enc: str | None = Field(default=None, max_length=4000)


def _auth_secret():
    global _secret_cache
    env_secret = (os.environ.get("AUTH_SECRET") or "").strip()
    if env_secret:
        return env_secret
    if _secret_cache is None:
        _secret_cache = agent_store.get_or_create_setting(
            "auth_secret", auth_service.new_secret
        )
    return _secret_cache


def _private_key():
    global _private_key_cache
    if _private_key_cache is None:
        _private_key_cache = agent_store.get_or_create_setting(
            "auth_private_key", auth_service.generate_rsa_keypair
        )
    return _private_key_cache


def _public_jwk():
    global _public_jwk_cache
    if _public_jwk_cache is None:
        _public_jwk_cache = auth_service.public_jwk_from_private(_private_key())
    return _public_jwk_cache


def _resolve_secret(payload, plain_field="password", enc_field="password_enc") -> str:
    encrypted = getattr(payload, enc_field, None)
    if encrypted:
        try:
            return auth_service.decrypt_password(_private_key(), encrypted)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="Could not read the encrypted password. Please refresh the page and try again.",
            ) from exc
    value = getattr(payload, plain_field, None)
    if value is None:
        raise HTTPException(status_code=400, detail="Password is required.")
    return value


def _resolve_password(payload) -> str:
    """Accept the RSA-OAEP encrypted password (browser) or a plain field (API clients)."""
    return _resolve_secret(payload)


def _is_https(request: Request):
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return proto.split(",")[0].strip().lower() == "https"


def _public_user(user: dict) -> dict:
    return {
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "created_at": user["created_at"],
    }


def _issue_tokens(request: Request, response: Response, user: dict) -> dict:
    access_token = auth_service.create_access_token(user["id"], _auth_secret())
    refresh_token = auth_service.new_refresh_token()
    agent_store.create_refresh_token(user["id"], auth_service.hash_token(refresh_token))
    response.set_cookie(
        key=REFRESH_COOKIE,
        value=refresh_token,
        max_age=agent_store.REFRESH_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path=REFRESH_COOKIE_PATH,
    )
    return {
        "user": _public_user(user),
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": auth_service.access_token_minutes() * 60,
    }


def get_current_user(request: Request) -> dict:
    """FastAPI dependency: require a valid Bearer access token."""
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Please log in to continue.")
    token = header[7:].strip()
    user_id = auth_service.decode_access_token(token, _auth_secret())
    if not user_id:
        raise HTTPException(
            status_code=401, detail="Your session has expired. Please log in again."
        )
    user = agent_store.get_user(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Account not found.")
    return user


def _check_auth_rate(request: Request):
    client_ip = request.client.host if request.client else "unknown"
    if not rate_limit.allow_auth(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts. Please wait a minute and try again.",
        )


@router.get("/public-key")
def public_key():
    """Public key (JWK) used by the browser to encrypt passwords before sending."""
    return _public_jwk()


@router.post("/register", status_code=201)
def register(payload: RegisterRequest, request: Request, response: Response):
    _check_auth_rate(request)
    if not payload.accept_privacy:
        raise HTTPException(
            status_code=400,
            detail="You must accept the Privacy Notice to create an account.",
        )
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required.")
    email = auth_service.normalize_email(payload.email)
    if not auth_service.valid_email(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    password = _resolve_password(payload)
    if len(password) < 8:
        raise HTTPException(
            status_code=400, detail="Password must be at least 8 characters."
        )
    if agent_store.get_user_by_email(email):
        raise HTTPException(
            status_code=409, detail="An account with this email already exists."
        )
    try:
        is_first_user = agent_store.count_users() == 0
        user = agent_store.create_user(
            name, email, auth_service.hash_password(password)
        )
        if is_first_user:
            # Companies created before auth existed belong to the first account.
            agent_store.claim_orphan_companies(user["id"])
        agent_store.record_consent(user["id"], agent_store.PRIVACY_VERSION)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _issue_tokens(request, response, user)


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response):
    _check_auth_rate(request)
    email = auth_service.normalize_email(payload.email)
    user = agent_store.get_user_by_email(email)
    password = _resolve_password(payload)
    if not user or not auth_service.verify_password(
        password, user["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return _issue_tokens(request, response, user)


@router.post("/refresh")
def refresh(request: Request, response: Response, payload: RefreshRequest | None = None):
    """Exchange a valid refresh token for a new access + refresh token pair."""
    token = (payload.refresh_token if payload else None) or request.cookies.get(
        REFRESH_COOKIE
    )
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token provided.")
    token_hash = auth_service.hash_token(token)
    user_id = agent_store.get_refresh_token_user(token_hash)
    if not user_id:
        raise HTTPException(
            status_code=401, detail="Refresh token is invalid or expired."
        )
    # Rotate: the old refresh token can only be used once.
    agent_store.delete_refresh_token(token_hash)
    user = agent_store.get_user(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Account not found.")
    return _issue_tokens(request, response, user)


@router.post("/logout")
def logout(request: Request, response: Response, payload: LogoutRequest | None = None):
    token = (payload.refresh_token if payload else None) or request.cookies.get(
        REFRESH_COOKIE
    )
    if token:
        agent_store.delete_refresh_token(auth_service.hash_token(token))
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH)
    return {"ok": True}


@router.get("/me")
def me(user: dict = Depends(get_current_user)):
    return user


@router.post("/change-password")
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: dict = Depends(get_current_user),
):
    current = _resolve_secret(payload, "current_password", "current_password_enc")
    new = _resolve_secret(payload, "new_password", "new_password_enc")
    if len(new) < 8:
        raise HTTPException(
            status_code=400, detail="New password must be at least 8 characters."
        )
    full = agent_store.get_user_by_email(user["email"])
    if not full or not auth_service.verify_password(current, full["password_hash"]):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")
    agent_store.update_user_password(user["id"], auth_service.hash_password(new))
    # Sign out all other sessions, then issue a fresh token pair for this one.
    agent_store.delete_refresh_tokens_for_user(user["id"])
    return _issue_tokens(request, response, full)


@router.delete("/account")
def delete_account(
    payload: DeleteAccountRequest,
    request: Request,
    response: Response,
    user: dict = Depends(get_current_user),
):
    full = agent_store.get_user_by_email(user["email"])
    password = _resolve_password(payload)
    if not full or not auth_service.verify_password(
        password, full["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Incorrect password.")
    agent_store.delete_account(user["id"])
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH)
    return {"deleted": True}
