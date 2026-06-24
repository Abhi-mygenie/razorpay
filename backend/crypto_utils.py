"""Fernet encrypt/decrypt helpers for tokens at rest.

Encrypted strings start with `gAAAAA` (Fernet's base64 header).
`encrypt()` and `decrypt()` are idempotent in the sense that they
detect already-encrypted input and leave it alone — this is used
by the migration script to safely re-run.
"""
from cryptography.fernet import Fernet, InvalidToken
from config import get_settings

_fernet: Fernet | None = None


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(get_settings().fernet_key)
    return _fernet


def is_encrypted(value: str) -> bool:
    """Cheap heuristic: Fernet tokens always start with `gAAAAA`."""
    return isinstance(value, str) and value.startswith("gAAAAA")


def encrypt(plaintext: str) -> str:
    if not plaintext:
        return plaintext
    if is_encrypted(plaintext):
        return plaintext  # idempotent
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt(ciphertext: str) -> str:
    if not ciphertext:
        return ciphertext
    if not is_encrypted(ciphertext):
        # Backward-compatible: row stored before migration is still plaintext
        return ciphertext
    try:
        return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as e:
        raise RuntimeError(
            "Failed to decrypt — FERNET_KEY likely rotated. "
            "Run scripts/migrate_encrypt_tokens.py with the OLD key first, then rotate."
        ) from e


def reset_cache() -> None:
    """For tests only."""
    global _fernet
    _fernet = None
