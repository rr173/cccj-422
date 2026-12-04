"""Ed25519 (RFC 8032) digital signatures implemented with the Python stdlib only.

This is a compact, self-contained implementation of the Ed25519 signature
scheme used by the anonymous locker simulation.  It is not a replacement for
an audited HSM-backed library in production; the project's trust-boundary
document notes that this module can be swapped for ``cryptography`` /
``libsodium`` because every protocol message uses the same hex-encoded
``(seed, public_key, signature)`` wire format.

Correctness is checked in ``tests/test_ed25519.py`` against:

* the RFC 8032 test vectors (where the full vector is embedded), and
* cross-verification with the system OpenSSL 3 ``ed25519`` implementation.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Tuple

# Curve order and prime field
P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493

# Twisted Edwards curve ed25519:  -x^2 + y^2 = 1 + d x^2 y^2
D = (-121665 * pow(121666, P - 2, P)) % P
I = pow(2, (P - 1) // 4, P)  # sqrt(-1) modulo P

# Base point B: y = 4/5 mod P, x chosen with even parity
_BY = (4 * pow(5, P - 2, P)) % P


def _recover_x(y: int, parity: int) -> int:
    """Recover the x coordinate for a given y and sign bit."""
    xx = ((y * y - 1) % P) * pow((D * y * y + 1) % P, P - 2, P) % P
    x = pow(xx, (P + 3) // 8, P)
    if (x * x - xx) % P != 0:
        x = x * I % P
    if (x & 1) != parity:
        x = P - x
    return x


_BX = _recover_x(_BY, 0)
# Extended homogeneous coordinates (X, Y, Z, T) with x = X/Z, y = Y/Z, T = XY/Z
B: Tuple[int, int, int, int] = (_BX, _BY, 1, _BX * _BY % P)
IDENTITY: Tuple[int, int, int, int] = (0, 1, 1, 0)


def _point_add(
    p: Tuple[int, int, int, int], q: Tuple[int, int, int, int]
) -> Tuple[int, int, int, int]:
    """Add two points in extended coordinates (complete formula for ed25519)."""
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % P
    b = (y1 + x1) * (y2 + x2) % P
    c = t1 * (2 * D) % P * t2 % P
    d = z1 * (2 * z2) % P
    e = (b - a) % P
    f = (d - c) % P
    g = (d + c) % P
    h = (b + a) % P
    return (e * f % P, g * h % P, f * g % P, e * h % P)


def _scalar_mult(
    scalar: int, point: Tuple[int, int, int, int]
) -> Tuple[int, int, int, int]:
    """Double-and-add scalar multiplication."""
    result = IDENTITY
    addend = point
    scalar %= L
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _encode(point: Tuple[int, int, int, int]) -> bytes:
    x, y, z, _t = point
    zinv = pow(z, P - 2, P)
    x = x * zinv % P
    y = y * zinv % P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode(raw: bytes) -> Tuple[int, int, int, int]:
    if len(raw) != 32:
        raise ValueError("ed25519 point encoding must be 32 bytes")
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    parity = (raw[31] >> 7) & 1
    x = _recover_x(y, parity)
    return (x, y, 1, x * y % P)


def _clamp(seed_hash_first_half: bytes) -> bytes:
    out = bytearray(seed_hash_first_half)
    out[0] &= 248
    out[31] &= 127
    out[31] |= 64
    return bytes(out)


def public_key_from_seed(seed: bytes) -> bytes:
    """Return the 32-byte Ed25519 public key for a 32-byte seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(_clamp(h[:32]), "little")
    return _encode(_scalar_mult(a, B))


def sign_message(message: bytes, seed: bytes) -> bytes:
    """Sign ``message`` with the 32-byte ``seed``; return 64-byte signature."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a_bytes = _clamp(h[:32])
    a = int.from_bytes(a_bytes, "little")
    prefix = h[32:]
    public = _encode(_scalar_mult(a, B))

    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % L
    r_point = _scalar_mult(r, B)
    r_enc = _encode(r_point)

    k = (
        int.from_bytes(
            hashlib.sha512(r_enc + public + message).digest(), "little"
        )
        % L
    )
    s = (r + k * a) % L
    return r_enc + s.to_bytes(32, "little")


def verify_message(message: bytes, signature: bytes, public_key: bytes) -> bool:
    """Verify an Ed25519 signature.  Returns ``True`` iff valid."""
    try:
        if len(signature) != 64 or len(public_key) != 32:
            return False
        r_enc = signature[:32]
        s = int.from_bytes(signature[32:], "little")
        if s >= L:
            return False
        r_point = _decode(r_enc)
        a_point = _decode(public_key)
        k = (
            int.from_bytes(
                hashlib.sha512(r_enc + public_key + message).digest(), "little"
            )
            % L
        )
        s_b = _scalar_mult(s, B)
        r_plus_ka = _point_add(r_point, _scalar_mult(k, a_point))
        return _encode(s_b) == _encode(r_plus_ka)
    except (ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class KeyPair:
    """An Ed25519 key pair with hex-friendly serialization."""

    seed: bytes
    public: bytes

    @classmethod
    def generate(cls) -> "KeyPair":
        seed = secrets.token_bytes(32)
        return cls(seed=seed, public=public_key_from_seed(seed))

    @classmethod
    def from_seed_hex(cls, seed_hex: str) -> "KeyPair":
        seed = bytes.fromhex(seed_hex)
        return cls(seed=seed, public=public_key_from_seed(seed))

    @property
    def public_hex(self) -> str:
        return self.public.hex()

    @property
    def seed_hex(self) -> str:
        return self.seed.hex()

    def sign(self, message: bytes) -> bytes:
        return sign_message(message, self.seed)

    def verify(self, message: bytes, signature: bytes) -> bool:
        return verify_message(message, signature, self.public)
