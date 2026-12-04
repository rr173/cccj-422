"""Deterministic canonical JSON and signed envelope helpers.

Every protocol message is a JSON object that is canonicalised with sorted
keys and compact separators before being signed.  Signatures are hex strings
inside the envelope under the ``sig`` field.  The signed bytes are always the
canonical encoding of the envelope *without* ``sig``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from .ed25519 import KeyPair, verify_message


def canonical(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON encoding (sorted keys, no whitespace)."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def seal(body: Dict[str, Any], key: KeyPair) -> Dict[str, Any]:
    """Sign ``body`` and return a new envelope with a hex ``sig`` field."""
    if "sig" in body:
        raise ValueError("cannot seal an envelope that already has a sig")
    signature = key.sign(canonical(body))
    return dict(body, sig=signature.hex())


def open_seal(envelope: Optional[Dict[str, Any]], public_hex: Optional[str]) -> Optional[Dict[str, Any]]:
    """Verify an envelope signature and return the unsigned body.

    Returns ``None`` for any malformed or invalid envelope.
    """
    if not isinstance(envelope, dict) or not isinstance(public_hex, str):
        return None
    sig_hex = envelope.get("sig")
    if not isinstance(sig_hex, str):
        return None
    try:
        signature = bytes.fromhex(sig_hex)
        public_key = bytes.fromhex(public_hex)
    except ValueError:
        return None
    body = {k: v for k, v in envelope.items() if k != "sig"}
    if not verify_message(canonical(body), signature, public_key):
        return None
    return body


def is_valid_seal(envelope: Optional[Dict[str, Any]], public_hex: Optional[str]) -> bool:
    return open_seal(envelope, public_hex) is not None
