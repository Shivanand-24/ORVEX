from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128

_password_hash = PasswordHash.recommended()
# Precomputed Argon2 dummy hash used to equalize timing when a user does not exist
# or has no stored password hash.
_DUMMY_PASSWORD_HASH = _password_hash.hash("orvex-dummy-timing-shield-value")


def validate_password_policy(password: str) -> str:
    """Validate password presence and length constraints without altering content."""
    if not isinstance(password, str) or not password or not password.strip():
        raise ValueError("Password cannot be blank.")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long."
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(
            f"Password must not exceed {PASSWORD_MAX_LENGTH} characters."
        )
    return password


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2."""
    validated = validate_password_policy(password)
    return _password_hash.hash(validated)


def verify_password(plain_password: str, password_hash: str | None) -> bool:
    """Verify a plaintext password against an Argon2 hash safely."""
    if (
        not isinstance(plain_password, str)
        or not plain_password
        or len(plain_password) > PASSWORD_MAX_LENGTH
        or not password_hash
        or not isinstance(password_hash, str)
    ):
        return False

    try:
        return _password_hash.verify(plain_password, password_hash)
    except (UnknownHashError, ValueError, TypeError):
        return False


def verify_dummy_password(plain_password: str) -> bool:
    """Run a constant-work Argon2 verification against a dummy hash."""
    candidate = (
        plain_password
        if isinstance(plain_password, str)
        and 0 < len(plain_password) <= PASSWORD_MAX_LENGTH
        else "invalid-placeholder"
    )
    try:
        _password_hash.verify(candidate, _DUMMY_PASSWORD_HASH)
    except (UnknownHashError, ValueError, TypeError):
        pass
    return False
