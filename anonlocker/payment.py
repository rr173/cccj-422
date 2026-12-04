"""付款端 (Payment side).

Trust boundary
--------------
The Payment side is the only component besides the Issuer that knows the
student's real payer identity, and it alone holds the deposit ledger.  Its
refund path is *pull-based*:

* the student authenticates with the payment token returned when they paid;
* the student hands over a return receipt signed by a pickup locker;
* Payment verifies the locker signature with the out-of-band registered
  locker public keys, rejects replayed receipt ids, and refunds the one
  held deposit.

Payment has **no** reference to the Issuer / Verifier / lockers and exposes
**no** API to list or enumerate the school's borrow records.  It only learns
about a borrow tag when a student voluntarily presents a receipt containing
it (stored as part of that individual refund record).
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Optional

from . import protocol as p
from .codec import open_seal
from .storage import atomic_write_json, read_json


class PaymentError(RuntimeError):
    pass


class Payment:
    def __init__(self, state_dir: str | Path,
                 locker_pubkeys: Dict[str, str], clock: Any):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.dir / "payment_ledger.json"
        # locker_id -> Ed25519 public key hex (trust anchors for receipts)
        self.locker_pubkeys: Dict[str, str] = dict(locker_pubkeys)
        self.clock = clock
        self._lock = threading.RLock()
        self._ledger: Dict[str, Any] = read_json(
            self.ledger_path,
            default={"deposits": {}, "tokens": {}, "used_receipts": {}},
        )
        self._ledger.setdefault("deposits", {})
        self._ledger.setdefault("tokens", {})
        self._ledger.setdefault("used_receipts", {})

    # ------------------------------------------------------------------ utils
    def _persist(self) -> None:
        atomic_write_json(self.ledger_path, self._ledger)

    def register_locker_key(self, locker_id: str, public_hex: str) -> None:
        self.locker_pubkeys[locker_id] = public_hex

    # ------------------------------------------------------------- deposits
    def pay_deposit(self, student_id: str, amount: int = 100,
                    week: Optional[int] = None) -> Dict[str, Any]:
        """Accept a deposit payment.

        At most one HELD deposit per student at a time: this is the concrete
        enforcement of "returned once -> never overcharged / double-held".
        """
        with self._lock:
            deposits = self._ledger["deposits"].setdefault(student_id, [])
            held = [d for d in deposits if d["state"] == "HELD"]
            if held:
                return {
                    "ok": False,
                    "reason": p.DEPOSIT_ALREADY_HELD,
                    "deposit_id": held[0]["deposit_id"],
                }
            deposit = {
                "deposit_id": p.new_id("dep-"),
                "student_id": student_id,
                "amount": int(amount),
                "state": "HELD",  # HELD -> REFUNDED
                "paid_week": week if week is not None else self.clock.week,
                "paid_at": self.clock.now(),
                "refund": None,
            }
            token = p.new_id("paytok-", 24)
            deposits.append(deposit)
            self._ledger["tokens"][token] = {
                "student_id": student_id,
                "deposit_id": deposit["deposit_id"],
            }
            self._persist()
            return {
                "ok": True,
                "deposit": deposit,
                "payment_token": token,
                "amount": amount,
            }

    def deposit_status(self, student_id: str) -> Dict[str, Any]:
        """Point query used by the Issuer at credential issuance."""
        with self._lock:
            for dep in reversed(self._ledger["deposits"].get(student_id, [])):
                if dep["state"] == "HELD":
                    return {
                        "status": "HELD",
                        "deposit_id": dep["deposit_id"],
                        "amount": dep["amount"],
                        "paid_week": dep["paid_week"],
                    }
            return {"status": "NONE"}

    def _authenticate(self, student_id: str, token: str) -> Optional[Dict[str, Any]]:
        record = self._ledger["tokens"].get(token)
        if record is None or record["student_id"] != student_id:
            return None
        return record

    def _refund_deposit(self, student_id: str, deposit_id: str,
                        reason: str, ref_id: str) -> Dict[str, Any]:
        for dep in self._ledger["deposits"].get(student_id, []):
            if dep["deposit_id"] == deposit_id:
                if dep["state"] == "REFUNDED":
                    return {"ok": True, "dedup": True, "refund": dep["refund"]}
                dep["state"] = "REFUNDED"
                dep["refund"] = {
                    "amount": dep["amount"],
                    "at": self.clock.now(),
                    "reason": reason,
                    "ref_id": ref_id,
                }
                self._persist()
                return {"ok": True, "refund": dep["refund"], "deposit_id": deposit_id}
        return {"ok": False, "reason": "DEPOSIT_NOT_FOUND"}

    def cancel_refund(self, student_id: str, cancellation_id: str) -> Dict[str, Any]:
        """Refund a deposit when cancellation succeeds with no loan out.

        Idempotent on ``cancellation_id``.
        """
        with self._lock:
            for dep in self._ledger["deposits"].get(student_id, []):
                if dep["state"] == "HELD":
                    return self._refund_deposit(
                        student_id, dep["deposit_id"],
                        reason="deposit_cancellation", ref_id=cancellation_id,
                    )
                if dep["state"] == "REFUNDED" and dep.get("refund", {}).get("ref_id") == cancellation_id:
                    return {"ok": True, "dedup": True, "refund": dep["refund"]}
            return {"ok": False, "reason": p.DEPOSIT_NOT_HELD}

    def refund_for_return(self, student_id: str, payment_token: str,
                          receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Refund the held deposit against a student-provided return receipt.

        The receipt is a signed locker envelope.  Payment verifies the locker
        signature, enforces single use of ``receipt_id`` and refunds the
        authenticated student's held deposit exactly once.
        """
        with self._lock:
            auth = self._authenticate(student_id, payment_token)
            if auth is None:
                return {"ok": False, "reason": p.BAD_PAYMENT_TOKEN}

            locker_id = receipt.get("locker_id")
            pub_hex = self.locker_pubkeys.get(locker_id) if isinstance(locker_id, str) else None
            body = open_seal(receipt, pub_hex)
            if body is None or body.get("kind") != "return_receipt":
                return {"ok": False, "reason": p.BAD_RECEIPT}

            receipt_id = body["receipt_id"]
            used = self._ledger["used_receipts"]
            if receipt_id in used:
                return {
                    "ok": False,
                    "reason": p.RECEIPT_REPLAY,
                    "already_used_at": used[receipt_id].get("at"),
                }

            deposit = next(
                (d for d in self._ledger["deposits"].get(student_id, [])
                 if d["deposit_id"] == auth["deposit_id"]),
                None,
            )
            if deposit is None or deposit["state"] != "HELD":
                return {"ok": False, "reason": p.DEPOSIT_NOT_HELD}

            used[receipt_id] = {
                "student_id": student_id,
                "locker_id": body["locker_id"],
                "week": body["week"],
                "tag": body["tag"],
                "event_id": body["event_id"],
                "at": self.clock.now(),
            }
            result = self._refund_deposit(
                student_id, deposit["deposit_id"],
                reason="return_receipt", ref_id=receipt_id,
            )
            if not result.get("ok"):
                # Roll back the receipt mark if refund failed (shouldn't happen).
                used.pop(receipt_id, None)
                self._persist()
                return result
            self._persist()
            return {
                "ok": True,
                "receipt_id": receipt_id,
                "refund": result["refund"],
                "amount": deposit["amount"],
            }

    # ------------------------------------------------------------- inspection
    def payment_records(self, student_id: str) -> list:
        """Return the payer's own deposit history (the payment side's view)."""
        return list(self._ledger["deposits"].get(student_id, []))

    def used_receipt_count(self) -> int:
        return len(self._ledger["used_receipts"])
