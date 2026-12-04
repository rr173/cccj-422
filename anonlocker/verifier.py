"""Online verification / coordination service (校验服务).

Responsibilities
----------------
1. Verify the Issuer signature on an anonymous weekly credential.
2. Hold the latest signed revocation list (published synchronously by the
   Issuer when a deposit cancellation succeeds).
3. Coordinate the two independent lockers: an atomic compare-and-set on the
   weekly ``tag`` ensures the same credential can complete a real cabinet
   opening at most once, even when both lockers present it in parallel.
4. Sign claim acknowledgements so lockers can authenticate the verdict.

Privacy boundary
----------------
The Verifier only ever sees credential fields (``cred_id``, ``week``,
``tag``) and the authenticated requesting ``locker_id``.  It has **no**
student identity, no deposit information and no Payment/Issuer identity
mapping.  Therefore the requirement "the verification service cannot look
up which locker a payer is at from the payer's identity" is enforced
structurally: there is no identity key in this store at all.

The in-process implementation uses one re-entrant lock plus atomic durable
JSON updates, which is the simulation equivalent of a single consistent
coordination service with a compare-and-set table.  The request/ack objects
are canonical signed JSON ready to be transported over HTTP in a deployment.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Optional

from . import protocol as p
from .codec import open_seal, seal
from .ed25519 import KeyPair
from .storage import atomic_write_json, read_json


class VerifierError(RuntimeError):
    pass


class Verifier:
    def __init__(self, state_dir: str | Path, issuer_public_hex: str,
                 verifier_key: KeyPair, locker_pubkeys: Dict[str, str],
                 clock: Any):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.revocation_path = self.dir / "revocation.json"
        self.claims_path = self.dir / "claims.json"

        self.issuer_public_hex = issuer_public_hex
        self.key = verifier_key
        self.verifier_public_hex = verifier_key.public_hex
        self.locker_pubkeys: Dict[str, str] = dict(locker_pubkeys)
        self.clock = clock

        self._lock = threading.RLock()
        self._revocation: Dict[str, Any] = read_json(
            self.revocation_path,
            default={"epoch": 0, "revoked_tags": [], "list_envelope": None},
        )
        self._revocation.setdefault("epoch", 0)
        self._revocation.setdefault("revoked_tags", [])
        self._revocation.setdefault("list_envelope", None)
        self._claims: Dict[str, Dict[str, Any]] = read_json(
            self.claims_path, default={}
        )

    # ------------------------------------------------------------- revocation
    def publish_revocation_list(self, list_envelope: Dict[str, Any]) -> Dict[str, Any]:
        """Validate, order and durably store a new signed revocation list.

        Called synchronously by the Issuer during cancellation; the
        cancellation is reported successful only after this returns.
        """
        with self._lock:
            body = open_seal(list_envelope, self.issuer_public_hex)
            if body is None or body.get("kind") != "revocation_list":
                raise VerifierError("revocation list has invalid Issuer signature")
            epoch = int(body["epoch"])
            if epoch <= int(self._revocation["epoch"]):
                raise VerifierError(
                    f"stale revocation epoch {epoch} <= {self._revocation['epoch']}"
                )
            # Roll forward cumulatively: a newer list can never un-revoke a
            # tag that an earlier epoch already revoked.
            merged_tags = sorted(
                set(self._revocation["revoked_tags"]) | set(body["revoked_tags"])
            )
            self._revocation = {
                "epoch": epoch,
                "revoked_tags": merged_tags,
                "list_envelope": list_envelope,
                "published_at": self.clock.now(),
                "cancellation_id": body.get("cancellation_id"),
            }
            atomic_write_json(self.revocation_path, self._revocation)
            return {
                "ok": True,
                "epoch": epoch,
                "revoked_count": len(merged_tags),
                "list_tag_count": len(body["revoked_tags"]),
                "durable": True,
            }

    @property
    def revocation_epoch(self) -> int:
        return int(self._revocation["epoch"])

    def is_revoked(self, tag: str) -> bool:
        return tag in set(self._revocation["revoked_tags"])

    # ----------------------------------------------------------------- claim
    def claim(self, request_envelope: Dict[str, Any]) -> Dict[str, Any]:
        """Atomically claim a credential's weekly tag for one locker."""
        with self._lock:
            locker_id = request_envelope.get("locker_id")
            locker_pub = self.locker_pubkeys.get(locker_id) if isinstance(locker_id, str) else None
            req = open_seal(request_envelope, locker_pub)
            if req is None or req.get("kind") != "claim_request":
                return {"ok": False, "reason": p.BAD_SIGNATURE if locker_pub else p.UNKNOWN_LOCKER}

            credential = req.get("credential")
            cred = open_seal(credential, self.issuer_public_hex)
            if cred is None or cred.get("kind") != "anon_credential":
                return {"ok": False, "reason": p.BAD_CREDENTIAL}

            tag = cred["tag"]
            week = int(cred["week"])

            if week != int(self.clock.week):
                return {
                    "ok": False,
                    "reason": p.WEEK_MISMATCH,
                    "detail": f"credential week {week} != current week {self.clock.week}",
                }

            if self.is_revoked(tag):
                return {
                    "ok": False,
                    "reason": p.REVOKED,
                    "epoch": self._revocation["epoch"],
                    "tag": tag,
                }

            existing = self._claims.get(tag)
            if existing is not None:
                # Exactly-once opening: the first claim wins forever.
                return {
                    "ok": False,
                    "reason": p.DOUBLE_SPEND,
                    "tag": tag,
                    "existing_claim_id": existing["claim_id"],
                    "existing_locker_id": existing["locker_id"],
                }

            claim_record = {
                "claim_id": p.new_id("clm-"),
                "tag": tag,
                "cred_id": cred["cred_id"],
                "week": week,
                "locker_id": locker_id,
                "ts": int(self.clock.now()),
                "status": "CLAIMED",
                "revocation_epoch": self._revocation["epoch"],
            }
            self._claims[tag] = claim_record
            atomic_write_json(self.claims_path, self._claims)

            ack = seal(p.claim_ack_body(claim_record), self.key)
            return {"ok": True, "ack": ack, "claim": claim_record}

    # ------------------------------------------------------------ reconciliation
    def get_claim(self, tag: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._claims.get(tag)

    def all_claims(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return dict(self._claims)

    def claims_for_locker(self, locker_id: str) -> list:
        with self._lock:
            return [c for c in self._claims.values() if c["locker_id"] == locker_id]
