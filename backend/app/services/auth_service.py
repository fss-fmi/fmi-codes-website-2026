"""Authentication service — JWT token management and password hashing"""

import logging
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from flask import current_app

from app.utils.hash_slots import hash_slot

logger = logging.getLogger(__name__)

# Read at call time so the E2E suite can lower it on this module (tests/e2e/conftest.py).
BCRYPT_ROUNDS = 12


def hash_password(password: str, *, shed: bool = True) -> str:
    """Hash a password using bcrypt, inside one of the pod's hash slots.

    Raises HashSlotsFullError (answered 429) when every slot stays busy. shed=False is for
    hashes a worker runs while it boots, which must never fail.
    """
    salt = bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
    with hash_slot() if shed else nullcontext():
        return bcrypt.hashpw(password.encode(), salt).decode()


def verify_password(password: str, hash_value: str) -> bool:
    """Verify a password against its bcrypt hash, inside one of the pod's hash slots."""
    with hash_slot():
        return bcrypt.checkpw(password.encode(), hash_value.encode())


def generate_token(user_id: int, role: str) -> str:
    """Generate a JWT access token.

    Args:
        user_id: The participant or mentor id.
        role: 'participant', 'mentor', or 'admin'.

    Returns:
        Encoded JWT string.
    """
    expiry_days = current_app.config.get("JWT_EXPIRY_DAYS", 3)
    now = datetime.now(UTC)
    payload = {
        "user_id": user_id,
        "role": role,
        "jti": str(uuid.uuid4()),  # H1: unique token ID for revocation tracking
        "iat": now,
        "exp": now + timedelta(days=expiry_days),
    }
    secret = current_app.config["JWT_SECRET_KEY"]
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_token(token: str) -> dict:
    """Decode and validate a JWT token.

    Returns:
        Decoded payload dict with 'user_id', 'role', and 'jti'.

    Raises:
        jwt.ExpiredSignatureError: If token expired.
        jwt.InvalidTokenError: If token is invalid.
    """
    secret = current_app.config["JWT_SECRET_KEY"]
    return jwt.decode(token, secret, algorithms=["HS256"])
