"""发放处 (Issuance desk) — the trusted identity root of the simulation.

The Issuer is the only party that deliberately holds the link between a
real student identity and the random weekly ``tag`` embedded in a credential
(see ``issuer_registry.json``).  Its other store, the anonymous lifecycle
ledger (``anon_ledger.json`` + ``events.jsonl``), is keyed only by ``tag``
and is fed by signed locker events; that is the "this week borrowed / still
pending return" anonymous record that must survive revocation.

Cancellation protocol
---------------------
``cancel_student`` builds a cumulative signed revocation list containing every
tag ever issued to that student (in particular all not-yet-claimed tickets),
publishes it to the Verifier **synchronously** and only reports success after
the Verifier durably stores the new epoch.  Already-opened tags remain in the
anonymous ledger untouched; return processing never consults revocation.

If a tag is still ``BORROWED`` (instrument not returned), the deposit stays
held and is refunded later against the locker-signed return receipt through
the Payment side.  Otherwise the deposit is refunded immediately via the
Payment cancellation path.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import protocol as p
from .codec import open_seal, seal
from .ed25519 import KeyPair
from .payment import Payment
from .storage import append_jsonl, atomic_write_json, read_json, read_jsonl


class IssuerError(RuntimeError):
    pass


class Issuer:
    def __init__(self, state_dir: str | Path, signing_key: KeyPair,
                 payment: Payment, locker_pubkeys: Dict[str, str], clock: Any):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.registry_path = self.dir / "issuer_registry.json"
        self.ledger_path = self.dir / "anon_ledger.json"
        self.events_path = self.dir / "events.jsonl"

        self.key = signing_key
        self.payment = payment
        self.locker_pubkeys: Dict[str, str] = dict(locker_pubkeys)
        self.clock = clock
        self.verifier = None  # wired by the world builder
        # Optional reservation/备货 service; its on_credential_revoked hook
        # releases live reservations when a weekly credential is cancelled.
        self.reservation = None

        self._lock = threading.RLock()
        self._registry: Dict[str, Any] = read_json(
            self.registry_path,
            default={"students": {}, "issues": [], "revoked_tags": []},
        )
        self._registry.setdefault("students", {})
        self._registry.setdefault("issues", [])
        # Global cumulative revocation set: every tag ever revoked stays
        # revoked in later epochs (revocation lists are cumulative).
        self._revoked_tags = set(self._registry.get("revoked_tags", []))
        self._ledger: Dict[str, Any] = read_json(self.ledger_path, default={})
        # Rebuild the delivered-event id set from the append-only log.
        self._seen_events = {e["event_id"] for e in read_jsonl(self.events_path)}

    def attach_verifier(self, verifier: Any) -> None:
        self.verifier = verifier

    # ------------------------------------------------------------- persistence
    def _persist_registry(self) -> None:
        atomic_write_json(self.registry_path, self._registry)

    def _persist_ledger(self) -> None:
        atomic_write_json(self.ledger_path, self._ledger)

    # --------------------------------------------------------------- identity
    def enroll_student(self, student_id: str, name: Optional[str] = None) -> Dict[str, Any]:
        """The desk knows the student's real identity and enrols them."""
        with self._lock:
            stu = self._registry["students"].setdefault(
                student_id,
                {
                    "student_id": student_id,
                    "name": name,
                    "enrolled_at": self.clock.now(),
                    "cancelled": False,
                    "cancellation_id": None,
                    "cancellation_epoch": None,
                    "last_cancellation": None,
                },
            )
            if name is not None:
                stu["name"] = name
            self._persist_registry()
            return dict(stu)

    def is_cancelled(self, student_id: str) -> bool:
        return bool(self._registry["students"].get(student_id, {}).get("cancelled"))

    def issue_records_for(self, student_id: str) -> List[Dict[str, Any]]:
        return [r for r in self._registry["issues"] if r["student_id"] == student_id]

    # -------------------------------------------------------------- issuance
    def issue_credential(self, student_id: str) -> Dict[str, Any]:
        """Issue the one anonymous weekly credential for a deposited student.

        The desk enforces: enrolled, not cancelled, deposit currently HELD at
        the Payment side, and no credential already issued to this student for
        the current simulated week.
        """
        with self._lock:
            stu = self._registry["students"].get(student_id)
            if stu is None:
                return {"ok": False, "reason": "STUDENT_NOT_ENROLLED"}
            if stu.get("cancelled"):
                return {"ok": False, "reason": p.STUDENT_CANCELLED}

            deposit = self.payment.deposit_status(student_id)
            if deposit.get("status") != "HELD":
                return {"ok": False, "reason": p.DEPOSIT_NOT_HELD}

            week = int(self.clock.week)
            if any(r["week"] == week for r in self._registry["issues"]
                   if r["student_id"] == student_id):
                return {"ok": False, "reason": p.ALREADY_ISSUED, "week": week}

            body = p.credential_body(week=week, issued_at=self.clock.now())
            credential = seal(body, self.key)
            record = {
                "cred_id": body["cred_id"],
                "student_id": student_id,
                "week": week,
                "tag": body["tag"],
                "issuer_signature": credential["sig"],
                "deposit_id": deposit["deposit_id"],
                "issued_at": self.clock.now(),
                "state": "ISSUED",
            }
            self._registry["issues"].append(record)
            self._persist_registry()
            return {"ok": True, "credential": credential, "record": record}

    # ------------------------------------------------------------ cancellation
    def cancel_student(self, student_id: str) -> Dict[str, Any]:
        """Temporarily cancel the deposit and revoke all outstanding tickets.

        Returns only after the Verifier has durably accepted the new
        revocation epoch, so "after cancellation succeeds the original ticket
        is rejected at every locker" holds synchronously.
        """
        with self._lock:
            stu = self._registry["students"].get(student_id)
            if stu is None:
                return {"ok": False, "reason": "STUDENT_NOT_ENROLLED"}
            if stu.get("cancelled"):
                return {"ok": True, "idempotent": True,
                        "cancellation": stu.get("last_cancellation")}

            cancellation_id = p.new_id("cancel-")
            records = self.issue_records_for(student_id)
            student_tags = sorted({r["tag"] for r in records})
            # Roll the student's tags into the global cumulative revocation set.
            self._revoked_tags |= set(student_tags)
            self._registry["revoked_tags"] = sorted(self._revoked_tags)
            epoch = int(self.verifier.revocation_epoch) + 1 if self.verifier else 1

            rl_body = p.revocation_list_body(
                epoch=epoch,
                tags=sorted(self._revoked_tags),
                week=int(self.clock.week),
                cancellation_id=cancellation_id,
                issued_at=self.clock.now(),
            )
            rl_envelope = seal(rl_body, self.key)

            # Synchronous publication: raises -> cancellation does NOT succeed.
            published = self.verifier.publish_revocation_list(rl_envelope) \
                if self.verifier else {"ok": True, "epoch": epoch, "durable": False}

            stu["cancelled"] = True
            stu["cancellation_id"] = cancellation_id
            stu["cancellation_epoch"] = epoch
            stu["cancelled_at"] = self.clock.now()

            pending_tags = [
                t for t in student_tags
                if self._ledger.get(t, {}).get("state") == "BORROWED"
            ]
            result: Dict[str, Any] = {
                "ok": True,
                "cancellation_id": cancellation_id,
                "epoch": epoch,
                "revoked_tags": student_tags,
                "cumulative_revoked_count": len(self._revoked_tags),
                "revocation_published": published,
                "pending_return_tags": pending_tags,
            }

            if pending_tags:
                # The used-but-revoked credential keeps its anonymous loan
                # record; the deposit is settled when the return receipt is
                # presented to Payment.
                result["payment"] = {
                    "action": "HOLD_DEPOSIT_UNTIL_RETURN_RECEIPT",
                    "pending_tags": pending_tags,
                }
            else:
                result["payment"] = self.payment.cancel_refund(
                    student_id, cancellation_id
                )

            stu["last_cancellation"] = result
            self._persist_registry()

            # Release any live reservations keyed by this student's weekly
            # tags ("取消凭据…释放预约").  Already-dispatched transport is
            # untouched and its goods are still received normally.
            if self.reservation is not None:
                result["reservation"] = self.reservation.on_credential_revoked(
                    student_tags, reason="credential_cancelled"
                )
                stu["last_cancellation"] = result
                self._persist_registry()
            return result

    # ------------------------------------------------------- locker event inbox
    def receive_event(self, event_envelope: Dict[str, Any]) -> Dict[str, Any]:
        """Receive a signed lifecycle event from a locker (idempotent)."""
        with self._lock:
            locker_id = event_envelope.get("locker_id")
            pub = self.locker_pubkeys.get(locker_id) if isinstance(locker_id, str) else None
            body = open_seal(event_envelope, pub)
            if body is None or body.get("kind") != "locker_event":
                return {"ok": False, "reason": p.BAD_SIGNATURE}

            event_id = body["event_id"]
            if event_id in self._seen_events:
                rec = self._ledger.get(body["tag"])
                return {
                    "ok": True, "dedup": True, "event_id": event_id,
                    "state": rec.get("state") if rec else None,
                }
            self._seen_events.add(event_id)
            append_jsonl(self.events_path, body)

            tag = body["tag"]
            etype = body["type"]
            if etype == "BORROW":
                record = self._ledger.get(tag)
                if record is None:
                    self._ledger[tag] = {
                        "tag": tag,
                        "week": body["week"],
                        "state": "BORROWED",  # 本周曾领 / 仍待归还
                        "claim_id": body.get("claim_id"),
                        "cred_id": body.get("cred_id"),
                        "borrow_locker": body["locker_id"],
                        "borrow_event": body,
                        "return_event": None,
                    }
                else:
                    # Defensive: a repeated distinct borrow for one tag must
                    # never overwrite the first fact.
                    record.setdefault("duplicate_borrow_events", []).append(body)
            elif etype == "RETURN":
                record = self._ledger.get(tag)
                if record is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD, "event_id": event_id}
                if record["state"] != "RETURNED":
                    record["state"] = "RETURNED"
                    record["return_event"] = body
                    record["return_locker"] = body["locker_id"]
            elif etype == "RECALL_REPLACE":
                # Recall replacement hand-over at a cabinet: the original
                # anonymous borrowing stays BORROWED (no settlement / receipt
                # / refund); only an append-only chain fact is recorded so the
                # delivered WAL event is acknowledged and replay-safe.  The
                # current due item moves inside the exchange/recall stores.
                record = self._ledger.get(tag)
                if record is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD,
                            "event_id": event_id}
                record.setdefault("recall_replacements", []).append({
                    "event_id": event_id,
                    "recall_id": body.get("recall_id"),
                    "old_item_id": body.get("recalled_item_id"),
                    "new_item_id": body.get("instrument_id"),
                    "locker_id": body["locker_id"],
                    "ts": body.get("ts"),
                })
            else:
                return {"ok": False, "reason": "UNKNOWN_EVENT_TYPE", "event_id": event_id}

            self._persist_ledger()
            return {"ok": True, "event_id": event_id, "state": self._ledger[tag]["state"]}

    # ------------------------------------------------------------- anonymous view
    def get_record(self, tag: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._ledger.get(tag)
            return dict(rec) if rec is not None else None

    def all_anonymous_records(self) -> Dict[str, Any]:
        with self._lock:
            return {t: dict(r) for t, r in self._ledger.items()}

    def event_delivered(self, event_id: str) -> bool:
        with self._lock:
            return event_id in self._seen_events
