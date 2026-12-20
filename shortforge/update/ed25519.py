"""Minimal pure-Python Ed25519 (RFC 8032) for release verification.

Used to verify signed release manifests with a pinned public key.
Implementation follows the RFC 8032 reference code (public domain
derivatives); only what we need: keypair generation (for CI/tests),
signing (tools/sign_release.py) and verification (launcher + updater).

No third-party crypto dependencies — stdlib only (hashlib).
"""

from __future__ import annotations

import hashlib
import os

p = 2**255 - 19
q = 2**252 + 27742317777372353535851937790883648493


def _inv(x: int) -> int:
    return pow(x, p - 2, p)


d = -121665 * _inv(121666) % p
I = pow(2, (p - 1) // 4, p)


def _x_recover(y: int) -> int:
    xx = (y * y - 1) * _inv(d * y * y + 1)
    x = pow(xx, (p + 3) // 8, p)
    if (x * x - xx) % p != 0:
        x = (x * I) % p
    if x % 2 != 0:
        x = p - x
    return x


def _is_on_curve(Point) -> bool:
    x, y = Point
    return (-x * x + y * y - 1 - d * x * x * y * y) % p == 0


def _edwards_add(P, Q):
    x1, y1 = P
    x2, y2 = Q
    x3 = (x1 * y2 + x2 * y1) * _inv(1 + d * x1 * x2 * y1 * y2)
    y3 = (y1 * y2 + x1 * x2) * _inv(1 - d * x1 * x2 * y1 * y2)
    return (x3 % p, y3 % p)


def _edwards_double(P):
    return _edwards_add(P, P)


def _scalar_mult(P, e: int):
    if e == 0:
        return (0, 1)
    Q = _scalar_mult(P, e // 2)
    Q = _edwards_double(Q)
    if e & 1:
        Q = _edwards_add(Q, P)
    return Q


def _encode_point(P) -> bytes:
    x, y = P
    bits = [(y >> i) & 1 for i in range(255)] + [x & 1]
    return bytes(sum(bits[i * 8 + j] << j for j in range(8))
                 for i in range(32))


def _decode_point(s: bytes):
    y = sum(b << (8 * i) for i, b in enumerate(s)) & ((1 << 255) - 1)
    sign = s[31] >> 7
    x = _x_recover(y)
    if x & 1 != sign:
        x = p - x
    P = (x, y)
    if not _is_on_curve(P):
        raise ValueError("Point not on curve")
    return P


def _H(m: bytes) -> bytes:
    return hashlib.sha512(m).digest()


def _secret_expand(secret: bytes) -> tuple[int, bytes]:
    h = _H(secret)
    a = int.from_bytes(h[:32], "little") & ((1 << 254) - 8)
    a |= 1 << 254
    return a, h[32:]


def _base():
    y = 4 * _inv(5)
    x = _x_recover(y)
    if x & 1:
        x = p - x
    P = (x, y)
    if not _is_on_curve(P):
        raise ValueError("base point broken")
    return P


_BASE = None


def _get_base():
    global _BASE
    if _BASE is None:
        _BASE = _base()
    return _BASE


def public_key(secret: bytes) -> bytes:
    if len(secret) != 32:
        raise ValueError("secret key must be 32 bytes")
    a, _ = _secret_expand(secret)
    return _encode_point(_scalar_mult(_get_base(), a))


def sign(secret: bytes, msg: bytes) -> bytes:
    a, prefix = _secret_expand(secret)
    A = _encode_point(_scalar_mult(_get_base(), a))
    r = int.from_bytes(_H(prefix + msg), "little") % q
    R = _encode_point(_scalar_mult(_get_base(), r))
    h = int.from_bytes(_H(R + A + msg), "little") % q
    s = (r + h * a) % q
    return R + s.to_bytes(32, "little")


def verify(public: bytes, msg: bytes, signature: bytes) -> bool:
    if len(public) != 32 or len(signature) != 64:
        return False
    try:
        A = _decode_point(public)
    except ValueError:
        return False
    Rs = signature[:32]
    s = int.from_bytes(signature[32:], "little")
    if s >= q:
        return False
    try:
        R = _decode_point(Rs)
    except ValueError:
        return False
    h = int.from_bytes(_H(Rs + public + msg), "little") % q
    sB = _scalar_mult(_get_base(), s)
    hA = _scalar_mult(A, h)
    return sB == _edwards_add(R, hA)


def generate_secret() -> bytes:
    """Generate a random 32-byte secret key (for CI / test keypairs)."""
    while True:
        candidate = os.urandom(32)
        # clamping happens in _secret_expand; any 32 bytes are fine
        return candidate


def keypair_b64() -> tuple[str, str]:
    """Return (secret_b64, public_b64)."""
    import base64

    secret = generate_secret()
    return (
        base64.b64encode(secret).decode(),
        base64.b64encode(public_key(secret)).decode(),
    )
