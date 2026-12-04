"""Protocol constants and message-body factories.

Wire objects are plain JSON-friendly dicts.  Components seal bodies with their
Ed25519 keys via :mod:`anonlocker.codec`.

Privacy vocabulary
------------------
* ``student_id`` : real identity, known only to the Issuer (school desk) and
  the Payment side (payer of record).
* ``tag``        : the per-(student, week) random anti-double-claim code.
  It is the only per-week pseudonym the lockers and the verification service
  ever see.  A fresh independent tag is generated for every weekly credential,
  so old and new weeks cannot be correlated from locker/verifier views.
* ``cred_id``    : unique id of one credential (used by the Issuer registry).
* ``event_id``   : id of a signed locker lifecycle event (WAL / ledger).
* ``receipt_id`` : single-use return receipt id (Payment replay protection).
"""

from __future__ import annotations

import secrets
from typing import Any, Dict, List, Optional

ISSUER_ID = "issuer-main"
VERIFIER_ID = "verifier-online"
LOCKER_A = "locker-a"
LOCKER_B = "locker-b"
LOCKER_IDS: List[str] = [LOCKER_A, LOCKER_B]

# Outcome / rejection reasons
OK = "OK"
BAD_SIGNATURE = "BAD_SIGNATURE"
BAD_CREDENTIAL = "BAD_CREDENTIAL"
BAD_ACK = "BAD_ACK"
BAD_REQUEST = "BAD_REQUEST"
UNKNOWN_LOCKER = "UNKNOWN_LOCKER"
WEEK_MISMATCH = "WEEK_MISMATCH"
REVOKED = "REVOKED"
DOUBLE_SPEND = "DOUBLE_SPEND"
DEPOSIT_NOT_HELD = "DEPOSIT_NOT_HELD"
DEPOSIT_ALREADY_HELD = "DEPOSIT_ALREADY_HELD"
ALREADY_ISSUED = "ALREADY_ISSUED"
STUDENT_CANCELLED = "STUDENT_CANCELLED"
NO_BORROW_RECORD = "NO_BORROW_RECORD"
ALREADY_RETURNED = "ALREADY_RETURNED"
BAD_PAYMENT_TOKEN = "BAD_PAYMENT_TOKEN"
BAD_RECEIPT = "BAD_RECEIPT"
RECEIPT_REPLAY = "RECEIPT_REPLAY"
LINK_DOWN = "LINK_DOWN"
NO_AVAILABLE_INSTRUMENT = "NO_AVAILABLE_INSTRUMENT"

# ---- Exchange (互换) subsystem reason codes ----
EXCHANGE_UNKNOWN_OP = "UNKNOWN_OP"
BATCH_EMPTY = "BATCH_EMPTY"
BATCH_TOO_LARGE = "BATCH_TOO_LARGE"
UNKNOWN_INTENT = "UNKNOWN_INTENT"
UNKNOWN_PLAN = "UNKNOWN_PLAN"
UNKNOWN_CATEGORY = "UNKNOWN_CATEGORY"
UNKNOWN_ITEM = "UNKNOWN_ITEM"
INTENT_EXISTS = "INTENT_EXISTS"
INTENT_NOT_ACTIVE = "INTENT_NOT_ACTIVE"
INTENT_HAS_PENDING_PLAN = "INTENT_HAS_PENDING_PLAN"
INTENT_WEEK_MISMATCH = "INTENT_WEEK_MISMATCH"
INTENT_ITEM_NOT_HELD = "INTENT_ITEM_NOT_HELD"
ITEM_NOT_REGISTERED = "ITEM_NOT_REGISTERED"
ITEM_NOT_BORROWED = "ITEM_NOT_BORROWED"
ITEM_ALREADY_OFFERED = "ITEM_ALREADY_OFFERED"
CATALOG_CONFLICT = "CATALOG_CONFLICT"
PLAN_NOT_PENDING = "PLAN_NOT_PENDING"
PLAN_INVALIDATED = "PLAN_INVALIDATED"
PLAN_ALREADY_SETTLED = "PLAN_ALREADY_SETTLED"
ALREADY_CONFIRMED = "ALREADY_CONFIRMED"
NOT_A_PARTICIPANT = "NOT_A_PARTICIPANT"
REQUEST_ID_CONFLICT = "REQUEST_ID_CONFLICT"
MISSING_ITEM_ID = "MISSING_ITEM_ID"
WRONG_RETURN_ITEM = "WRONG_RETURN_ITEM"
EXCHANGE_NOT_ENABLED = "EXCHANGE_NOT_ENABLED"

# ---- Reservation / stock-prepositioning (预约备货) reason codes ----
RESERVATION_UNKNOWN_OP = "RESERVATION_UNKNOWN_OP"
RESERVATION_INTERNAL_ERROR = "RESERVATION_INTERNAL_ERROR"
BAD_SLOT = "BAD_SLOT"
SLOT_NOT_FUTURE = "SLOT_NOT_FUTURE"
UNKNOWN_ORDER = "UNKNOWN_ORDER"
NOT_ORDER_OWNER = "NOT_ORDER_OWNER"
ORDER_EXISTS = "ORDER_EXISTS"
ORDER_NOT_ACTIVE = "ORDER_NOT_ACTIVE"
ORDER_FULFILLED = "ORDER_FULFILLED"
ORDER_EXPIRED = "ORDER_EXPIRED"
CREDENTIAL_ALREADY_USED = "CREDENTIAL_ALREADY_USED"
PICKUP_TOO_EARLY = "PICKUP_TOO_EARLY"
PICKUP_IN_PROGRESS = "PICKUP_IN_PROGRESS"
GOODS_NOT_ARRIVED = "GOODS_NOT_ARRIVED"
ORDER_PLAN_INFEASIBLE = "ORDER_PLAN_INFEASIBLE"
RESERVATION_UNKNOWN_CATEGORY = "RESERVATION_UNKNOWN_CATEGORY"
UNKNOWN_TRIP = "UNKNOWN_TRIP"
TRIP_EXISTS = "TRIP_EXISTS"
TRIP_NOT_SCHEDULED = "TRIP_NOT_SCHEDULED"
TRIP_NOT_DEPARTED = "TRIP_NOT_DEPARTED"
TRIP_ALREADY_DEPARTED = "TRIP_ALREADY_DEPARTED"
TRIP_ALREADY_RECEIVED = "TRIP_ALREADY_RECEIVED"
TRIP_DEPARTURE_WINDOW_PASSED = "TRIP_DEPARTURE_WINDOW_PASSED"
TRIP_CAPACITY_EXCEEDED = "TRIP_CAPACITY_EXCEEDED"
TRIP_LOAD_INVALID = "TRIP_LOAD_INVALID"
TRIP_RECEIPT_MISMATCH = "TRIP_RECEIPT_MISMATCH"
ETA_NOT_LATER = "ETA_NOT_LATER"
INVENTORY_CATEGORY_CONFLICT = "INVENTORY_CATEGORY_CONFLICT"
INVENTORY_LOCATION_CONFLICT = "INVENTORY_LOCATION_CONFLICT"
ORDER_ALREADY_ACTIVE = "ORDER_ALREADY_ACTIVE"
WALKIN_NO_STOCK = "WALKIN_NO_STOCK"
WALKIN_RESERVATION_CONFLICT = "WALKIN_RESERVATION_CONFLICT"

# ---- Recall by physical item id (按实物编号召回) reason codes ----
RECALL_UNKNOWN_OP = "RECALL_UNKNOWN_OP"
RECALL_INTERNAL_ERROR = "RECALL_INTERNAL_ERROR"
RECALL_REASON_REQUIRED = "RECALL_REASON_REQUIRED"
RECALL_ITEM_UNKNOWN = "RECALL_ITEM_UNKNOWN"
RECALL_ITEM_UNCATEGORIZED = "RECALL_ITEM_UNCATEGORIZED"
RECALL_OPEN_EXISTS = "RECALL_OPEN_EXISTS"
UNKNOWN_RECALL = "UNKNOWN_RECALL"
RECALL_CASE_CLOSED = "RECALL_CASE_CLOSED"
RECALL_NOT_TAKEN_OVER = "RECALL_NOT_TAKEN_OVER"
RECALL_BORROW_NOT_FOUND = "RECALL_BORROW_NOT_FOUND"
RECALL_ITEM_NOT_CURRENT_DUE = "RECALL_ITEM_NOT_CURRENT_DUE"
RECALL_ITEM_NOT_RECALLED = "RECALL_ITEM_NOT_RECALLED"
RECALL_ITEM_BLOCKED = "RECALL_ITEM_BLOCKED"
RECALL_REPLACEMENT_UNAVAILABLE = "RECALL_REPLACEMENT_UNAVAILABLE"
RECALL_REPLACEMENT_CONFLICT = "RECALL_REPLACEMENT_CONFLICT"
RECALL_BAD_LOCKER = "RECALL_BAD_LOCKER"


def new_id(prefix: str, random_bytes: int = 16) -> str:
    """Return ``prefix`` + cryptographically random hex."""
    return f"{prefix}{secrets.token_hex(random_bytes)}"


def credential_body(week: int, tag: Optional[str] = None,
                    cred_id: Optional[str] = None,
                    issued_at: Optional[int] = None) -> Dict[str, Any]:
    """Unsigned body of the anonymous weekly credential ("原票")."""
    return {
        "kind": "anon_credential",
        "v": 1,
        "issuer": ISSUER_ID,
        "cred_id": cred_id or new_id("cred-"),
        "week": int(week),
        # Weekly anti-double-claim code: 128 bits of independent randomness.
        "tag": tag or new_id("tg-", 16),
        "issued_at": issued_at if issued_at is not None else 0,
    }


def revocation_list_body(epoch: int, tags: List[str], week: int,
                         cancellation_id: str, issued_at: int,
                         reason: str = "desk_cancellation") -> Dict[str, Any]:
    """Signed cumulative revocation list published by the Issuer."""
    return {
        "kind": "revocation_list",
        "v": 1,
        "issuer": ISSUER_ID,
        "epoch": int(epoch),
        "week": int(week),
        "reason": reason,
        "cancellation_id": cancellation_id,
        # Cumulative set of revoked tags; sorted for canonical stability.
        "revoked_tags": sorted(set(tags)),
        "issued_at": int(issued_at),
    }


def claim_request_body(locker_id: str, credential: Dict[str, Any],
                       ts: int, nonce: Optional[str] = None) -> Dict[str, Any]:
    """Locker -> Verifier atomic claim request (signed by the locker)."""
    return {
        "kind": "claim_request",
        "locker_id": locker_id,
        "ts": int(ts),
        "nonce": nonce or new_id("nonce-", 8),
        "credential": credential,
    }


def claim_ack_body(claim: Dict[str, Any]) -> Dict[str, Any]:
    """Verifier -> Locker signed claim acknowledgement."""
    return {
        "kind": "claim_ack",
        "v": 1,
        "verifier": VERIFIER_ID,
        "claim_id": claim["claim_id"],
        "tag": claim["tag"],
        "cred_id": claim["cred_id"],
        "week": claim["week"],
        "locker_id": claim["locker_id"],
        "revocation_epoch": claim["revocation_epoch"],
        "ts": claim["ts"],
    }


def locker_event_body(event_type: str, locker_id: str, week: int, tag: str,
                      ts: int, event_id: Optional[str] = None,
                      **extra: Any) -> Dict[str, Any]:
    """Signed lifecycle event appended to a locker WAL and sent to the desk."""
    body: Dict[str, Any] = {
        "kind": "locker_event",
        "v": 1,
        "event_id": event_id or new_id("ev-"),
        "type": event_type,  # "BORROW" or "RETURN"
        "locker_id": locker_id,
        "week": int(week),
        "tag": tag,
        "ts": int(ts),
    }
    body.update(extra)
    return body


def return_receipt_body(receipt_id: str, locker_id: str, week: int, tag: str,
                        event_id: str, instrument_id: str, ts: int) -> Dict[str, Any]:
    """Locker-signed return receipt handed to the student for the Payment side."""
    return {
        "kind": "return_receipt",
        "v": 1,
        "receipt_id": receipt_id,
        "locker_id": locker_id,
        "week": int(week),
        "tag": tag,
        "event_id": event_id,
        "instrument_id": instrument_id,
        "ts": int(ts),
    }


# The exact field set a locker WAL / receipt is allowed to contain.  Used by
# the trust-boundary tests to prove no identity/deposit fields ever leak to
# the cabinet side.  The two exchange-era keys record the physical item that
# was actually handed back after a swap and the original pickup item, so the
# original borrow record stays intact.
LOCKER_EVENT_ALLOWED_KEYS = {
    "kind", "v", "event_id", "type", "locker_id", "week", "tag", "ts",
    "claim_id", "cred_id", "instrument_id", "slot_id", "borrow_locker", "sig",
    "original_instrument_id", "swap_deal_id", "reservation_id",
    # Recall (按实物编号召回) era fields: RECALL_REPLACE handover events carry
    # the recall number, the faulty item handed back and the client request id
    # used for cabinet-level exactly-once replay.
    "recall_id", "recalled_item_id", "request_id",
}
RECEIPT_ALLOWED_KEYS = {
    "kind", "v", "receipt_id", "locker_id", "week", "tag", "event_id",
    "instrument_id", "ts", "sig", "original_instrument_id", "swap_deal_id",
}
VERIFIER_STORE_FORBIDDEN_SUBSTRINGS = ("stu-", "student_id", "deposit", "payment_token")
