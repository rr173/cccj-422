"""独立取货柜 (pickup locker) simulation.

Each locker is an independent party with its own Ed25519 key and its own
state directory containing:

* ``wal.jsonl``   - append-only, fsynced signed lifecycle events (the local
                    fact log that survives a crash/restart);
* ``outbox.json``- event ids not yet acknowledged by the Issuer;
* ``cabinet.json``- simulated cabinet slots / instrument state (only *opening*
                    is simulated; no real hardware is driven);
* ``receipts.jsonl`` - return receipts this locker has signed;
* ``key.json``    - its Ed25519 seed (simulation key storage).

At borrow time the locker first obtains an atomic claim verdict from the
online Verifier (CAS on the weekly tag), and only then performs the simulated
opening and durably records the BORROW event.  The event is pushed to the
Issuer through a best-effort outbox; if the link drops after opening, the
event stays in the WAL/outbox and is replayed after restart/reconnect, which
is exactly the reconciliation requirement.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import protocol as p
from .codec import open_seal, seal
from .ed25519 import KeyPair
from .idempotency import IdempotencyStore, RequestConflict
from .network import LinkDown, SimLink
from .storage import append_jsonl, atomic_write_json, read_json, read_jsonl


class Locker:
    def __init__(self, locker_id: str, state_dir: str | Path, key: KeyPair,
                 issuer_public_hex: str, verifier_public_hex: str,
                 clock: Any, link: Optional[SimLink] = None,
                 slot_count: int = 10, exchange: Any = None,
                 reservation: Any = None, recall: Any = None):
        self.locker_id = locker_id
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key = key
        self.public_hex = key.public_hex
        self.issuer_public_hex = issuer_public_hex
        self.verifier_public_hex = verifier_public_hex
        self.clock = clock
        self.link = link or SimLink(f"link-{locker_id}")
        # Optional exchange service.  When absent (or when this locker is not
        # among the exchange-enabled libraries) return processing is exactly
        # the legacy flow with no incoming-item id check.
        self.exchange = exchange
        # Optional reservation / stock-prepositioning service.  When absent
        # (or this locker is not reservation-enabled) borrow/return keep the
        # legacy behaviour exactly.
        self.reservation = reservation
        # Optional recall-by-item service; the recall replacement endpoint is
        # the cabinet-side hand-over that writes the signed RECALL_REPLACE WAL.
        self.recall = recall
        self._lock = threading.RLock()

        self.wal_path = self.dir / "wal.jsonl"
        self.outbox_path = self.dir / "outbox.json"
        self.cabinet_path = self.dir / "cabinet.json"
        self.receipts_path = self.dir / "receipts.jsonl"
        self.key_path = self.dir / "key.json"
        # Request-id ledger for exchange-era returns (exactly-once 收件).
        self.return_idem = IdempotencyStore(self.dir / "return_requests.json", clock)
        # Request-id ledger for reservation pickups (exactly-once 开柜/领用).
        self.pickup_idem = IdempotencyStore(self.dir / "pickup_requests.json", clock)
        # Request-id ledger for recall replacements (exactly-once 换发交割).
        self.recall_replace_idem = IdempotencyStore(
            self.dir / "recall_replace_requests.json", clock)

        # Persist the key so a restart can reconstruct the same locker identity.
        atomic_write_json(self.key_path, {"locker_id": locker_id, "seed_hex": key.seed_hex})

        self.wal: List[Dict[str, Any]] = read_jsonl(self.wal_path)
        self._wal_by_id: Dict[str, Dict[str, Any]] = {e["event_id"]: e for e in self.wal}

        outbox = read_json(self.outbox_path, default={"pending": []})
        self.pending: List[str] = list(outbox.get("pending", []))

        self.cabinet: Dict[str, Any] = read_json(
            self.cabinet_path,
            default={
                "locker_id": locker_id,
                "slots": [
                    {
                        "slot_id": f"slot-{i:02d}",
                        "instrument_id": f"inst-{locker_id}-{i:02d}",
                        "status": "AVAILABLE",
                        "tag": None,
                    }
                    for i in range(slot_count)
                ],
            },
        )
        self.cabinet.setdefault("slots", [])
        self._persist_cabinet()

    # ------------------------------------------------------------- restart
    @classmethod
    def restart(cls, locker_id: str, state_dir: str | Path,
                issuer_public_hex: str, verifier_public_hex: str,
                clock: Any, link: Optional[SimLink] = None) -> "Locker":
        key_doc = read_json(Path(state_dir) / "key.json")
        if not key_doc or "seed_hex" not in key_doc:
            raise FileNotFoundError(f"no persisted key for locker {locker_id}")
        key = KeyPair.from_seed_hex(key_doc["seed_hex"])
        return cls(locker_id, state_dir, key, issuer_public_hex,
                   verifier_public_hex, clock, link=link)

    def crash(self) -> None:
        """Simulate a hard crash: all in-memory state is discarded.

        Every fact was fsynced to the WAL/outbox/cabinet files before the
        crash point, so ``Locker.restart`` can recover.
        """
        self._crashed = True  # noqa: just a marker for scripts

    # ------------------------------------------------------------- persistence
    def _persist_outbox(self) -> None:
        atomic_write_json(self.outbox_path, {"pending": self.pending})

    def _persist_cabinet(self) -> None:
        atomic_write_json(self.cabinet_path, self.cabinet)

    def _emit(self, body: Dict[str, Any]) -> Dict[str, Any]:
        envelope = seal(body, self.key)
        with self._lock:
            append_jsonl(self.wal_path, envelope)
            self.wal.append(envelope)
            self._wal_by_id[body["event_id"]] = envelope
            if body["event_id"] not in self.pending:
                self.pending.append(body["event_id"])
            self._persist_outbox()
        return envelope

    def flush_outbox(self, issuer: Any) -> Dict[str, Any]:
        """Replay all undelivered WAL events to the Issuer (idempotent)."""
        delivered: List[str] = []
        errors: List[str] = []
        with self._lock:
            for event_id in list(self.pending):
                envelope = self._wal_by_id.get(event_id)
                if envelope is None:
                    self.pending.remove(event_id)
                    continue
                try:
                    ack = self.link.call(issuer.receive_event, envelope)
                except LinkDown as exc:
                    errors.append(str(exc))
                    break
                except Exception as exc:  # service-side rejection
                    errors.append(f"{type(exc).__name__}: {exc}")
                    break
                if not ack.get("ok"):
                    errors.append(f"{event_id}: {ack.get('reason')}")
                    break
                self.pending.remove(event_id)
                delivered.append(event_id)
            self._persist_outbox()
        return {
            "delivered": delivered,
            "errors": errors,
            "still_pending": list(self.pending),
        }

    # ------------------------------------------------------------- cabinet sim
    def _assign_instrument(self, tag: str, claim_id: str,
                           cred_id: str) -> Dict[str, Any]:
        with self._lock:
            slot = next((s for s in self.cabinet["slots"] if s["status"] == "AVAILABLE"), None)
            if slot is None:
                idx = len(self.cabinet["slots"])
                slot = {
                    "slot_id": f"slot-{idx:02d}",
                    "instrument_id": f"inst-{self.locker_id}-{idx:02d}",
                    "status": "AVAILABLE",
                    "tag": None,
                }
                self.cabinet["slots"].append(slot)
            slot["status"] = "TAKEN"
            slot["tag"] = tag
            slot["claim_id"] = claim_id
            slot["cred_id"] = cred_id
            slot["opened_at"] = self.clock.now()
            self._persist_cabinet()
            return dict(slot)

    def cabinet_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.cabinet))

    def _assign_specific_instrument(self, instrument_id: str, tag: str,
                                    claim_id: str, cred_id: str) -> Dict[str, Any]:
        """Mark the cabinet slot holding a *specific* registered item as taken.

        Reservation / gated walk-in fulfilment hands out the exact physical
        instrument the stock arrangement allocated; the slot is found by its
        registered id (or created with that id).
        """
        with self._lock:
            slot = next((s for s in self.cabinet["slots"]
                         if s.get("instrument_id") == instrument_id), None)
            if slot is None:
                idx = len(self.cabinet["slots"])
                slot = {
                    "slot_id": f"slot-{idx:02d}",
                    "instrument_id": instrument_id,
                    "status": "AVAILABLE",
                    "tag": None,
                }
                self.cabinet["slots"].append(slot)
            slot["status"] = "TAKEN"
            slot["tag"] = tag
            slot["claim_id"] = claim_id
            slot["cred_id"] = cred_id
            slot["opened_at"] = self.clock.now()
            self._persist_cabinet()
            return dict(slot)

    def wal_bodies(self) -> List[Dict[str, Any]]:
        """Return verified unsigned event bodies from the WAL."""
        bodies = []
        for env in self.wal:
            body = open_seal(env, self.public_hex)
            if body is not None:
                bodies.append(body)
        return bodies

    # ---------------------------------------------------------------- borrow
    def borrow(self, credential: Dict[str, Any], verifier: Any, issuer: Any,
               barrier: Optional[Any] = None,
               category: Optional[str] = None) -> Dict[str, Any]:
        """Present a weekly credential and (if the Verifier CAS wins) open.

        Legacy mode (no reservation service or this locker not reservation
        enabled): the cabinet assigns its next free simulated slot exactly as
        before.  Reservation-enabled pilot cabinets additionally run the
        walk-in stock gate: only a registered in-stock item is handed out, and
        the chosen item may be removed only if every active reservation can
        still be fulfilled; the exact gated item is recorded in the BORROW
        event and booked out in the reservation inventory.  The gate runs
        BEFORE the Verifier claim, so a rejected walk-in never consumes the
        weekly credential.
        """
        cred = open_seal(credential, self.issuer_public_hex)
        if cred is None or cred.get("kind") != "anon_credential":
            return {"ok": False, "reason": p.BAD_CREDENTIAL}
        if int(cred["week"]) != int(self.clock.week):
            return {
                "ok": False,
                "reason": p.WEEK_MISMATCH,
                "detail": f"credential week {cred['week']} != current {self.clock.week}",
            }

        walkin_item_id: Optional[str] = None
        reservation_enabled = (
            self.reservation is not None
            and self.reservation.is_library_enabled(self.locker_id)
        )
        if reservation_enabled:
            gate = self.reservation.authorize_walkin(
                cred["tag"], self.locker_id, category,
            )
            if not gate.get("ok"):
                # No claim / opening / credential consumption happened.
                return gate
            walkin_item_id = gate["item_id"]

        # Contention hook used by the parallel double-spend test.
        if barrier is not None:
            barrier.wait()

        request_body = p.claim_request_body(
            locker_id=self.locker_id,
            credential=credential,
            ts=self.clock.now(),
        )
        request_envelope = seal(request_body, self.key)
        verdict = verifier.claim(request_envelope)
        if not verdict.get("ok"):
            if walkin_item_id is not None:
                self.reservation.release_walkin_hold(
                    walkin_item_id, cred["tag"], reason=verdict.get("reason"),
                )
            return verdict

        ack = open_seal(verdict["ack"], self.verifier_public_hex)
        if ack is None or ack.get("kind") != "claim_ack":
            if walkin_item_id is not None:
                self.reservation.release_walkin_hold(
                    walkin_item_id, cred["tag"], reason=p.BAD_ACK,
                )
            return {"ok": False, "reason": p.BAD_ACK}

        tag = ack["tag"]
        # The single authorization has been won; now perform the simulated
        # opening and make the fact durable BEFORE any desk message is sent.
        if walkin_item_id is not None:
            slot = self._assign_specific_instrument(
                walkin_item_id, tag, ack["claim_id"], ack["cred_id"])
        else:
            slot = self._assign_instrument(tag, ack["claim_id"], ack["cred_id"])

        event_body = p.locker_event_body(
            event_type="BORROW",
            locker_id=self.locker_id,
            week=cred["week"],
            tag=tag,
            ts=self.clock.now(),
            claim_id=ack["claim_id"],
            cred_id=ack["cred_id"],
            instrument_id=slot["instrument_id"],
            slot_id=slot["slot_id"],
        )
        event_envelope = self._emit(event_body)

        # Best-effort immediate delivery; a link drop is the modelled
        # failure window and the outbox keeps the event for reconciliation.
        flush = self.flush_outbox(issuer)

        walkin_settlement = None
        if walkin_item_id is not None:
            walkin_settlement = self.reservation.complete_walkin(
                walkin_item_id, tag, event_body["event_id"], ack["claim_id"],
            )

        return {
            "ok": True,
            "opened": True,
            "simulated_door": "OPENED (simulation only; no real hardware)",
            "locker_id": self.locker_id,
            "tag": tag,
            "week": cred["week"],
            "cred_id": ack["cred_id"],
            "claim_id": ack["claim_id"],
            "event_id": event_body["event_id"],
            "instrument_id": slot["instrument_id"],
            "slot_id": slot["slot_id"],
            "revocation_epoch": ack["revocation_epoch"],
            "delivery": flush,
            "reservation_walkin": walkin_settlement,
        }

    # ------------------------------------------------- reserved pickup (预约领用)
    def reserved_pickup(self, credential: Dict[str, Any], reservation_id: str,
                        verifier: Any, issuer: Any,
                        request_id: Optional[str] = None) -> Dict[str, Any]:
        """Fulfil one reservation at this cabinet with the weekly credential.

        The whole operation is request-id idempotent (``pickup_requests.json``):
        a retried response loss returns the original result and never opens a
        second cabinet / moves an item twice.  The reservation service is the
        pre-claim linearization point (item must be received in this cabinet);
        the Verifier tag CAS then preserves the existing anti-double-claim
        guarantee and the signed BORROW WAL keeps 开柜核账.
        """
        cred = open_seal(credential, self.issuer_public_hex)
        if cred is None or cred.get("kind") != "anon_credential":
            return {"ok": False, "reason": p.BAD_CREDENTIAL}
        if int(cred["week"]) != int(self.clock.week):
            return {
                "ok": False,
                "reason": p.WEEK_MISMATCH,
                "detail": f"credential week {cred['week']} != current {self.clock.week}",
            }
        content = {"credential": credential, "reservation_id": reservation_id}
        try:
            if request_id:
                result, replayed = self.pickup_idem.call(
                    request_id, "reserved_pickup", content,
                    lambda: self._reserved_pickup_once(
                        credential, cred, reservation_id, verifier, issuer),
                )
                if isinstance(result, dict):
                    result = dict(result)
                    result["replayed"] = replayed
                return result
            return self._reserved_pickup_once(
                credential, cred, reservation_id, verifier, issuer)
        except RequestConflict as exc:
            return {"ok": False, "reason": p.REQUEST_ID_CONFLICT,
                    "detail": str(exc)}

    def _reserved_pickup_once(self, credential: Dict[str, Any],
                             cred: Dict[str, Any], reservation_id: str,
                             verifier: Any, issuer: Any) -> Dict[str, Any]:
        tag = cred["tag"]

        # Crash/retry recovery window: the BORROW fact may already be durable
        # in this locker's WAL (opening happened) while the reservation
        # completion / idempotency response was lost.  Converge from the WAL
        # instead of claiming or opening a second time.
        for body in self.wal_bodies():
            if body.get("type") == "BORROW" \
                    and body.get("reservation_id") == reservation_id \
                    and body.get("tag") == tag:
                completion = self.reservation.complete_pickup(
                    reservation_id, tag, body.get("instrument_id"),
                    body["event_id"], body.get("claim_id"),
                ) if self.reservation is not None else {"ok": True}
                return {
                    "ok": True,
                    "opened": True,
                    "recovered_from_wal": True,
                    "simulated_door": "OPENED (simulation only; no real hardware)",
                    "locker_id": self.locker_id,
                    "tag": tag,
                    "week": cred["week"],
                    "reservation_id": reservation_id,
                    "event_id": body["event_id"],
                    "instrument_id": body.get("instrument_id"),
                    "slot_id": body.get("slot_id"),
                    "claim_id": body.get("claim_id"),
                    "reservation_completion": completion,
                }

        if self.reservation is None:
            return {"ok": False, "reason": p.BAD_REQUEST,
                    "detail": "reservation service not attached to this locker"}

        # Pre-claim authorization: ownership, agreed slot and physical arrival.
        # Any rejection here returns BEFORE the Verifier CAS -> the weekly tag
        # is not consumed (important for goods-still-in-transit failures).
        prepared = self.reservation.prepare_pickup(
            tag, reservation_id, self.locker_id,
        )
        if not prepared.get("ok"):
            return prepared
        item_id = prepared["item_id"]

        request_body = p.claim_request_body(
            locker_id=self.locker_id,
            credential=credential,
            ts=self.clock.now(),
        )
        request_envelope = seal(request_body, self.key)
        verdict = verifier.claim(request_envelope)
        if not verdict.get("ok"):
            self.reservation.abort_pickup(
                reservation_id, tag, reason=verdict.get("reason"),
            )
            return verdict

        ack = open_seal(verdict["ack"], self.verifier_public_hex)
        if ack is None or ack.get("kind") != "claim_ack":
            self.reservation.abort_pickup(reservation_id, tag, reason=p.BAD_ACK)
            return {"ok": False, "reason": p.BAD_ACK}

        claim_tag = ack["tag"]
        slot = self._assign_specific_instrument(
            item_id, claim_tag, ack["claim_id"], ack["cred_id"])

        event_body = p.locker_event_body(
            event_type="BORROW",
            locker_id=self.locker_id,
            week=cred["week"],
            tag=claim_tag,
            ts=self.clock.now(),
            claim_id=ack["claim_id"],
            cred_id=ack["cred_id"],
            instrument_id=item_id,
            slot_id=slot["slot_id"],
            reservation_id=reservation_id,
        )
        event_envelope = self._emit(event_body)
        flush = self.flush_outbox(issuer)

        completion = self.reservation.complete_pickup(
            reservation_id, claim_tag, item_id,
            event_body["event_id"], ack["claim_id"],
        )

        return {
            "ok": True,
            "opened": True,
            "simulated_door": "OPENED (simulation only; no real hardware)",
            "locker_id": self.locker_id,
            "tag": claim_tag,
            "week": cred["week"],
            "cred_id": ack["cred_id"],
            "claim_id": ack["claim_id"],
            "event_id": event_body["event_id"],
            "reservation_id": reservation_id,
            "instrument_id": item_id,
            "slot_id": slot["slot_id"],
            "revocation_epoch": ack["revocation_epoch"],
            "delivery": flush,
            "reservation_completion": completion,
        }

    # ---------------------------------------------------------------- return
    def return_item(self, credential: Dict[str, Any], issuer: Any,
                    presented_item_id: Optional[str] = None,
                    request_id: Optional[str] = None) -> Dict[str, Any]:
        """Accept a returned instrument and sign a return receipt.

        Legacy behaviour (exchange subsystem absent or this locker not
        exchange-enabled): the receipt records the instrument from the
        original BORROW event and no incoming id is checked.

        Exchange-enabled lockers additionally verify ``presented_item_id``
        against the item this borrowing currently owes (which after a settled
        swap is the swapped-in physical item).  A mismatch rejects the return
        before any RETURN event or receipt is produced.  The original pickup
        instrument stays in the immutable BORROW record; the RETURN event and
        receipt carry both the returned id and ``original_instrument_id``.

        When ``request_id`` is supplied the whole acceptance is idempotent:
        a resend with the same id/content returns the original result (same
        receipt); the same request id with changed content is rejected.
        """
        cred = open_seal(credential, self.issuer_public_hex)
        if cred is None or cred.get("kind") != "anon_credential":
            return {"ok": False, "reason": p.BAD_CREDENTIAL}

        content = {"credential": credential,
                   "presented_item_id": presented_item_id}
        try:
            if request_id:
                result, replayed = self.return_idem.call(
                    request_id, "return_item", content,
                    lambda: self._return_once(cred, issuer, presented_item_id),
                )
                if isinstance(result, dict):
                    result = dict(result)
                    result["replayed"] = replayed
                return result
            return self._return_once(cred, issuer, presented_item_id)
        except RequestConflict as exc:
            return {"ok": False, "reason": p.REQUEST_ID_CONFLICT,
                    "detail": str(exc)}

    def _return_once(self, cred: Dict[str, Any], issuer: Any,
                     presented_item_id: Optional[str]) -> Dict[str, Any]:
        tag = cred["tag"]
        record = issuer.get_record(tag)
        if record is None:
            return {"ok": False, "reason": p.NO_BORROW_RECORD, "tag": tag}
        if record.get("state") == "RETURNED":
            return {"ok": False, "reason": p.ALREADY_RETURNED, "tag": tag}

        borrow_event = record["borrow_event"]
        original_item_id = borrow_event.get("instrument_id")

        exchange_verdict: Optional[Dict[str, Any]] = None
        returned_item_id = original_item_id
        extra_event: Dict[str, Any] = {}
        extra_receipt: Dict[str, Any] = {}

        exchange_enabled = (
            self.exchange is not None
            and self.exchange.is_library_enabled(self.locker_id)
        )
        if exchange_enabled:
            if not isinstance(presented_item_id, str) or not presented_item_id.strip():
                return {"ok": False, "reason": p.MISSING_ITEM_ID, "tag": tag}
            # The exchange call is the linearization point for the overlap of
            # return vs. confirm/withdraw/rollover: it either accepts the
            # current-due item and invalidates pending rings, or rejects.
            exchange_verdict = self.exchange.accept_return(
                tag, presented_item_id.strip(), self.locker_id,
            )
            if not exchange_verdict.get("ok"):
                return exchange_verdict
            returned_item_id = exchange_verdict["accepted_item_id"]
            if exchange_verdict.get("original_item_id") \
                    and exchange_verdict["original_item_id"] != returned_item_id:
                extra_event["original_instrument_id"] = \
                    exchange_verdict["original_item_id"]
                extra_receipt["original_instrument_id"] = \
                    exchange_verdict["original_item_id"]
            if exchange_verdict.get("swap_deal_id"):
                extra_event["swap_deal_id"] = exchange_verdict["swap_deal_id"]
                extra_receipt["swap_deal_id"] = exchange_verdict["swap_deal_id"]

        event_body = p.locker_event_body(
            event_type="RETURN",
            locker_id=self.locker_id,
            week=cred["week"],
            tag=tag,
            ts=self.clock.now(),
            claim_id=record.get("claim_id"),
            instrument_id=returned_item_id,
            borrow_locker=borrow_event.get("locker_id"),
            **extra_event,
        )
        event_envelope = self._emit(event_body)
        flush = self.flush_outbox(issuer)

        # Reservation stock accounting: the actually returned physical item
        # (the scanned id, which after a settled swap is the swapped-in item)
        # enters the RECEIVING cabinet's stock by its real id.  The hook is
        # idempotent on the RETURN event id and safe to replay.
        reservation_return: Optional[Dict[str, Any]] = None
        if self.reservation is not None \
                and self.reservation.is_library_enabled(self.locker_id):
            stock_item_id = returned_item_id
            if isinstance(presented_item_id, str) and presented_item_id.strip():
                stock_item_id = presented_item_id.strip()
            reservation_return = self.reservation.accept_returned_item(
                stock_item_id, self.locker_id, tag=tag,
                return_event_id=event_body["event_id"],
            )

        receipt_body = p.return_receipt_body(
            receipt_id=p.new_id("rcp-"),
            locker_id=self.locker_id,
            week=cred["week"],
            tag=tag,
            event_id=event_body["event_id"],
            instrument_id=returned_item_id,
            ts=self.clock.now(),
        )
        receipt_body.update(extra_receipt)
        receipt = seal(receipt_body, self.key)
        append_jsonl(self.receipts_path, receipt)

        return {
            "ok": True,
            "accepted": True,
            "simulated_door": "RETURN ACCEPTED (simulation only)",
            "locker_id": self.locker_id,
            "tag": tag,
            "return_event_id": event_body["event_id"],
            "instrument_id": returned_item_id,
            "original_instrument_id": extra_receipt.get(
                "original_instrument_id", original_item_id),
            "swap_deal_id": extra_receipt.get("swap_deal_id"),
            "receipt": receipt,
            "delivery": flush,
            "exchange": exchange_verdict,
            "reservation_return": reservation_return,
        }

    # ------------------------------------------------- recall replacement (换发)
    def recall_replace(self, credential: Dict[str, Any], issuer: Any,
                       presented_item_id: Optional[str],
                       request_id: Optional[str] = None,
                       recall_id: Optional[str] = None) -> Dict[str, Any]:
        """Teller-at-cabinet recall replacement (换发).

        The student hands back the recalled faulty item which must be the
        physical item the borrowing currently owes (swap/replacement aware);
        the recall core chooses and commits a same-category available
        replacement preserving all active reservations, moves the borrowing's
        due pointer and quarantines the faulty item at THIS cabinet.  This
        endpoint then records a signed ``RECALL_REPLACE`` WAL event (the
        cabinet hand-over fact, delivered to the Issuer like BORROW/RETURN)
        and marks the replacement slot taken.  No Verifier claim, no return
        receipt and no money movement happen here: the original borrowing is
        later settled by the ordinary return flow and its one refund.

        Request-id idempotent via ``recall_replace_requests.json``: same id +
        same content returns the original result; same id changed content is
        rejected.  A durable WAL event with the same cabinet request id also
        provides crash recovery before the idempotency record was written.
        """
        cred = open_seal(credential, self.issuer_public_hex)
        if cred is None or cred.get("kind") != "anon_credential":
            return {"ok": False, "reason": p.BAD_CREDENTIAL}
        if isinstance(presented_item_id, str):
            presented_item_id = presented_item_id.strip()
        content = {
            "credential": credential,
            "presented_item_id": presented_item_id,
            "recall_id": recall_id,
        }
        try:
            if request_id:
                result, replayed = self.recall_replace_idem.call(
                    request_id, "recall_replace", content,
                    lambda: self._recall_replace_once(
                        cred, credential, issuer, presented_item_id,
                        recall_id, request_id),
                )
                if isinstance(result, dict):
                    result = dict(result)
                    result["replayed"] = replayed
                return result
            return self._recall_replace_once(
                cred, credential, issuer, presented_item_id, recall_id, None)
        except RequestConflict as exc:
            return {"ok": False, "reason": p.REQUEST_ID_CONFLICT,
                    "detail": str(exc)}

    def _recall_replace_once(self, cred: Dict[str, Any],
                             credential: Dict[str, Any], issuer: Any,
                             presented_item_id: Optional[str],
                             recall_id_hint: Optional[str],
                             request_id: Optional[str]) -> Dict[str, Any]:
        if self.recall is None:
            return {"ok": False, "reason": p.BAD_REQUEST,
                    "detail": "recall service not attached to this locker"}

        # Crash/retry recovery window: the hand-over WAL fact may already be
        # durable while the idempotency response/record was lost.
        if request_id:
            for body in self.wal_bodies():
                if body.get("type") == "RECALL_REPLACE" \
                        and body.get("request_id") == request_id:
                    return {
                        "ok": True,
                        "replaced": True,
                        "recovered_from_wal": True,
                        "simulated_door": "RECALL REPLACEMENT HANDOVER "
                                          "(simulation only; recovered)",
                        "locker_id": self.locker_id,
                        "tag": body.get("tag"),
                        "week": body.get("week"),
                        "recall_id": body.get("recall_id"),
                        "returned_item_id": body.get("recalled_item_id"),
                        "replacement_item_id": body.get("instrument_id"),
                        "event_id": body.get("event_id"),
                    }

        if recall_id_hint:
            case_view = self.recall.get_case(recall_id_hint)
            if not case_view.get("ok") \
                    or case_view["recall"].get("item_id") != presented_item_id \
                    or case_view["recall"].get("status") != "OPEN":
                return {"ok": False, "reason": p.RECALL_ITEM_NOT_RECALLED,
                        "recall_id": recall_id_hint,
                        "presented_item_id": presented_item_id}

        verdict = self.recall.replace_issue_once(
            credential, self.locker_id, presented_item_id)
        if not verdict.get("ok"):
            return verdict

        rc_id = verdict["recall_id"]
        old_id = verdict["returned_item_id"]
        new_id = verdict["replacement_item_id"]
        tag = verdict["tag"]

        # Mark the simulated cabinet slot holding the delivered replacement.
        # There is deliberately NO Verifier claim: the original weekly tag was
        # already claimed at the original borrowing and replacement grants no
        # new weekly qualification.
        slot = self._assign_specific_instrument(
            new_id, tag, None, cred.get("cred_id"))

        event_body = p.locker_event_body(
            event_type="RECALL_REPLACE",
            locker_id=self.locker_id,
            week=cred["week"],
            tag=tag,
            ts=self.clock.now(),
            cred_id=cred.get("cred_id"),
            instrument_id=new_id,
            slot_id=slot["slot_id"],
            recall_id=rc_id,
            recalled_item_id=old_id,
            request_id=request_id,
        )
        event_envelope = self._emit(event_body)
        flush = self.flush_outbox(issuer)

        return {
            "ok": True,
            "replaced": True,
            "simulated_door": "RECALL REPLACEMENT HANDED OVER "
                              "(simulation only; no real hardware)",
            "locker_id": self.locker_id,
            "tag": tag,
            "week": cred["week"],
            "cred_id": cred.get("cred_id"),
            "recall_id": rc_id,
            "returned_item_id": old_id,
            "replacement_item_id": new_id,
            "category": verdict.get("category"),
            "event_id": event_body["event_id"],
            "slot_id": slot["slot_id"],
            "receipt": None,
            "refund_receipt": None,
            "deposit_settled": False,
            "no_new_qualification": True,
            "preserved_orders": verdict.get("preserved_orders", []),
            "candidates": verdict.get("candidates", []),
            "delivery": flush,
            "recall": verdict,
        }

    # ------------------------------------------------------------ reconciliation
    def reconcile(self, issuer: Any, verifier: Any) -> Dict[str, Any]:
        """Restart-time reconciliation: replay outbox and cross-check facts."""
        flush = self.flush_outbox(issuer)
        claim_checks: List[Dict[str, Any]] = []
        delivery_checks: List[Dict[str, Any]] = []
        borrow_count = return_count = 0

        for body in self.wal_bodies():
            if body["type"] == "BORROW":
                borrow_count += 1
                claim = verifier.get_claim(body["tag"])
                claim_ok = bool(
                    claim is not None
                    and claim["claim_id"] == body.get("claim_id")
                    and claim["locker_id"] == self.locker_id
                )
                claim_checks.append({
                    "event_id": body["event_id"],
                    "tag": body["tag"],
                    "claim_id": body.get("claim_id"),
                    "ok": claim_ok,
                })
                delivery_checks.append({
                    "event_id": body["event_id"],
                    "tag": body["tag"],
                    "issuer_delivered": issuer.event_delivered(body["event_id"]),
                })
            elif body["type"] == "RETURN":
                return_count += 1
                delivery_checks.append({
                    "event_id": body["event_id"],
                    "tag": body["tag"],
                    "issuer_delivered": issuer.event_delivered(body["event_id"]),
                })

        ok = (
            not flush["errors"]
            and not flush["still_pending"]
            and all(c["ok"] for c in claim_checks)
            and all(c["issuer_delivered"] for c in delivery_checks)
        )
        return {
            "ok": ok,
            "locker_id": self.locker_id,
            "wal_events": len(self.wal),
            "borrow_events": borrow_count,
            "return_events": return_count,
            "flush": flush,
            "claim_checks": claim_checks,
            "delivery_checks": delivery_checks,
        }
