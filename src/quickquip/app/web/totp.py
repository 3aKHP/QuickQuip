"""RFC 6238 / RFC 4226 TOTP core primitives using Python standard library only."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import struct
import time
from urllib.parse import quote, urlencode

DEFAULT_TOTP_ALGORITHM = "SHA1"
DEFAULT_TOTP_DIGITS = 6
DEFAULT_TOTP_PERIOD = 30
DEFAULT_TOTP_WINDOW = 1
DEFAULT_SECRET_BYTES = 20
MIN_SECRET_BYTES = 16

_SUPPORTED_ALGORITHMS = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}
_STRIP_SEPARATORS_RE = re.compile(r"[\s-]+")


def generate_secret_b32(num_bytes: int = DEFAULT_SECRET_BYTES) -> str:
    """Generate a high-entropy random TOTP seed encoded as unpadded Base32."""
    if num_bytes < MIN_SECRET_BYTES:
        raise ValueError(f"TOTP secret must be at least {MIN_SECRET_BYTES} bytes")
    raw = secrets.token_bytes(num_bytes)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def decode_secret_b32(secret_b32: str) -> bytes:
    """Validate and decode a Base32-encoded TOTP secret."""
    if not isinstance(secret_b32, str):
        raise ValueError("TOTP secret must be a string")
    cleaned = _STRIP_SEPARATORS_RE.sub("", secret_b32).upper()
    if not cleaned:
        raise ValueError("TOTP secret is empty")
    if "=" in cleaned:
        stripped = cleaned.rstrip("=")
        if "=" in stripped or len(cleaned) % 8 != 0:
            raise ValueError("TOTP secret has invalid Base32 padding")
        padded = cleaned
    else:
        padding = (-len(cleaned)) % 8
        padded = cleaned + ("=" * padding)
    try:
        raw = base64.b32decode(padded, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("TOTP secret is not valid Base32") from exc
    if len(raw) < MIN_SECRET_BYTES:
        raise ValueError(f"TOTP secret too short ({len(raw)} bytes < {MIN_SECRET_BYTES})")
    return raw


def normalize_totp_code(raw_code: str, *, digits: int = DEFAULT_TOTP_DIGITS) -> str | None:
    """Normalize a user-entered TOTP code; return None if format is invalid."""
    if not isinstance(raw_code, str):
        return None
    cleaned = _STRIP_SEPARATORS_RE.sub("", raw_code)
    if len(cleaned) != digits or not cleaned.isascii() or not cleaned.isdigit():
        return None
    return cleaned


def time_step_for_timestamp(timestamp: float, *, period: int = DEFAULT_TOTP_PERIOD) -> int:
    """Compute floor(timestamp / period) per RFC 6238."""
    if period <= 0:
        raise ValueError("TOTP period must be positive")
    return int(timestamp) // period


def compute_totp(
    secret: bytes,
    step: int,
    *,
    digits: int = DEFAULT_TOTP_DIGITS,
    algorithm: str = DEFAULT_TOTP_ALGORITHM,
) -> str:
    """Compute HOTP/TOTP value for a given counter step."""
    if step < 0:
        raise ValueError("TOTP step must be non-negative")
    if digits < 6 or digits > 8:
        raise ValueError("TOTP digits must be between 6 and 8")
    digest_fn = _SUPPORTED_ALGORITHMS.get(algorithm.upper())
    if digest_fn is None:
        raise ValueError(f"Unsupported TOTP algorithm: {algorithm!r}")
    counter_bytes = struct.pack(">Q", step)
    mac = hmac.new(secret, counter_bytes, digest_fn).digest()
    offset = mac[-1] & 0x0F
    binary = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    code_int = binary % (10**digits)
    return f"{code_int:0{digits}d}"


def verify_totp_code(
    secret_b32: str,
    raw_code: str,
    *,
    timestamp: float | None = None,
    period: int = DEFAULT_TOTP_PERIOD,
    digits: int = DEFAULT_TOTP_DIGITS,
    algorithm: str = DEFAULT_TOTP_ALGORITHM,
    window: int = DEFAULT_TOTP_WINDOW,
) -> int | None:
    """Verify a TOTP code within [-window, +window] steps and return matched step or None."""
    normalized = normalize_totp_code(raw_code, digits=digits)
    if normalized is None:
        return None
    if window < 0:
        raise ValueError("TOTP window must be non-negative")
    secret = decode_secret_b32(secret_b32)
    now = time.time() if timestamp is None else float(timestamp)
    current_step = time_step_for_timestamp(now, period=period)
    matched: int | None = None
    expected_bytes = normalized.encode("ascii")
    for offset in range(-window, window + 1):
        candidate_step = current_step + offset
        if candidate_step < 0:
            continue
        candidate_code = compute_totp(
            secret, candidate_step, digits=digits, algorithm=algorithm
        ).encode("ascii")
        if hmac.compare_digest(candidate_code, expected_bytes) and matched is None:
            matched = candidate_step
    return matched


def build_otpauth_uri(
    secret_b32: str,
    *,
    issuer: str = "QuickQuip",
    account: str = "admin",
    algorithm: str = DEFAULT_TOTP_ALGORITHM,
    digits: int = DEFAULT_TOTP_DIGITS,
    period: int = DEFAULT_TOTP_PERIOD,
) -> str:
    """Build a standard otpauth://totp/... provisioning URI."""
    decode_secret_b32(secret_b32)
    clean_issuer = (issuer or "QuickQuip").strip() or "QuickQuip"
    clean_account = (account or "admin").strip() or "admin"
    clean_secret = _STRIP_SEPARATORS_RE.sub("", secret_b32).upper()
    label = f"{quote(clean_issuer, safe='')}:{quote(clean_account, safe='')}"
    query = urlencode(
        [
            ("secret", clean_secret),
            ("issuer", clean_issuer),
            ("algorithm", algorithm.upper()),
            ("digits", str(digits)),
            ("period", str(period)),
        ],
        quote_via=quote,
    )
    return f"otpauth://totp/{label}?{query}"
