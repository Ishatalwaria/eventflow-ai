"""Hashing for machine API secrets.

API secrets are 256-bit random values from ``secrets.token_urlsafe(32)``, so they
cannot be guessed or brute-forced from a hash. Slow password hashing (PBKDF2) adds
nothing for them; it only spends ~tens of milliseconds of CPU on every API request.
A single SHA-256 digest, compared in constant time, is the standard choice for
high-entropy tokens. User passwords keep Django's slow hasher.
"""

import hashlib
import hmac

from django.contrib.auth.hashers import check_password

SHA256_PREFIX = "sha256$"


def hash_api_secret(secret: str) -> str:
    return SHA256_PREFIX + hashlib.sha256(secret.encode("utf-8")).hexdigest()


def verify_api_secret(secret: str, stored_hash: str) -> tuple[bool, bool]:
    """Return ``(matches, needs_upgrade)``.

    Hashes written before the switch to SHA-256 are Django password hashes. They are
    still accepted, and ``needs_upgrade`` tells the caller to store the fast hash.
    """
    if stored_hash.startswith(SHA256_PREFIX):
        return hmac.compare_digest(hash_api_secret(secret), stored_hash), False
    matches = check_password(secret, stored_hash)
    return matches, matches
