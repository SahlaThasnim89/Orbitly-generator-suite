"""Password hashing, JWT access tokens, refresh tokens, and validation helpers."""

import base64
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
DEFAULT_ACCESS_MINUTES = 15

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def access_token_minutes():
    raw = os.environ.get("ACCESS_TOKEN_MINUTES", "")
    try:
        minutes = int(raw) if raw else DEFAULT_ACCESS_MINUTES
    except ValueError:
        minutes = DEFAULT_ACCESS_MINUTES
    return max(1, min(minutes, 1440))


def create_access_token(user_id, secret):
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=access_token_minutes())
    payload = {
        "sub": user_id,
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int(expires.timestamp()),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_access_token(token, secret):
    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if payload.get("typ") != "access":
        return None
    return payload.get("sub")


def new_refresh_token():
    return secrets.token_urlsafe(48)


def new_secret():
    return secrets.token_hex(32)


# ---------------------------------------------------------------------------
# Transport encryption for passwords (RSA-OAEP) so plaintext never appears
# in browser network payloads. Passwords are still scrypt-hashed at rest.
# ---------------------------------------------------------------------------

def generate_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


def _b64url_uint(value):
    length = max(1, (value.bit_length() + 7) // 8)
    return base64.urlsafe_b64encode(value.to_bytes(length, "big")).rstrip(b"=").decode("ascii")


def public_jwk_from_private(private_pem):
    private_key = serialization.load_pem_private_key(
        private_pem.encode("ascii"), password=None
    )
    numbers = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "n": _b64url_uint(numbers.n),
        "e": _b64url_uint(numbers.e),
        "alg": "RSA-OAEP-256",
        "use": "enc",
        "ext": True,
        "key_ops": ["encrypt"],
    }


def decrypt_password(private_pem, encrypted_b64):
    ciphertext = base64.b64decode(encrypted_b64.encode("ascii"))
    private_key = serialization.load_pem_private_key(
        private_pem.encode("ascii"), password=None
    )
    plaintext = private_key.decrypt(
        ciphertext,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return plaintext.decode("utf-8")


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=SCRYPT_MAXMEM,
    )
    return "scrypt${}${}${}${}${}".format(
        SCRYPT_N,
        SCRYPT_R,
        SCRYPT_P,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password, stored):
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=SCRYPT_MAXMEM,
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def new_session_token():
    return secrets.token_urlsafe(32)


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email):
    return (email or "").strip().lower()


def valid_email(email):
    return bool(_EMAIL_RE.match(email or ""))
