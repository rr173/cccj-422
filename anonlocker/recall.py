"""Recall-by-physical-item-number service (按实物编号召回).

This subsystem sits beside the existing anonymous borrowing / exchange /
reservation services and implements the school-side recall workflow for the
two pilot cabinets (both exchange- and reservation-enabled):

* The school registers a recall case for one *registered physical item* with
  a reason.  Registration takes effect immediately: the item leaves stock
  planning, walk-in issuance and exchange matching; every pending swap ring
  containing the item is invalidated and the other participants are freed to
  re-register under the existing rules.
* The teller always sees who handles the item next, derived from the
  authoritative state of the neighbouring stores:
    - in-cabinet item  -> 待检柜 (quarantined at that cabinet);
    - departed trip    -> 已发车次 + 目的柜 (fixed manifest/receipt rules);
    - issued to student-> 待收回 (anonymous weekly tag, no identity).
* A recalled item is taken into cabinet inspection only when it physically
  reaches a cabinet (registration of an in-stock item, destination receipt of
  a departed manifest, or a normal return / recall replacement hand-back).
  Only then may the teller confirm repair with that recall number, which
  restores the item to available stock at that cabinet; the same physical item
  can be recalled again afterwards (a new case).
* A student may query their current recalls with their *original* sealed
  weekly credential even after the week rolled over or the credential was
  revoked / can no longer be used for new issuance.  The query verifies only
  the Issuer signature; it never checks the current week or the revocation
  list, exactly like the existing return path.
* At any pilot cabinet the student may instead *replace* the recalled item:
  the cabinet verifies the handed-back id is the one the borrowing currently
  owes (which after settled swaps / earlier replacements is the item actually
  in hand), picks the lexicographically smallest same-category item that is
  really in stock at that cabinet and whose removal still leaves every active
  reservation feasible.  Replacement changes the borrowing's due item to the
  new physical item but creates no new qualification, no deposit settlement and
  no refund receipt; the original borrowing's single refund still happens
  later through the original return-receipt / Payment flow.

Privacy boundary mirrors exchange/reservation: this store is keyed by
``recall_id`` / ``item_id`` / anonymous ``tag`` and never stores a student id,
deposit or payment token.  It authenticates credentials with the Issuer
*public* key only and drives the other services through duck-typed references
(no module imports of issuer/locker/exchange/reservation/payment/world), so
``boundary.recall_source_isolated`` can enforce the source boundary.

All mutating entries are request-id idempotent via
:class:`anonlocker.idempotency.IdempotencyStore`; the unified
:meth:`RecallService.call` dispatcher is the HTTP-isomorphic backend entry.
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import protocol as p
from .codec import open_seal, seal
from .ed25519 import KeyPair
from .idempotency import IdempotencyStore, RequestConflict
from .storage import append_jsonl, atomic_write_json, read_json, read_jsonl

RECALL_SERVICE_ID = "recall-main"

# Case lifecycle.  OPEN means the recall is in force and the item has not yet
# been repaired/closed.  A case becomes CLOSED only after the teller
# confirms repair following a real cabinet takeover.
RC_OPEN = "OPEN"
RC_CLOSED = "CLOSED"

# Derived next-handler dispositions (computed from the authoritative stores,
# never stored as a mutable "current location" that a late report could
# overwrite).
D_CABINET = "INSPECTION_CABINET"   # 在柜件：待检柜
D_TRANSIT = "IN_TRANSIT"           # 在途件：已发车次 + 目的柜
D_STUDENT = "STUDENT_RETURN"       # 已发给学生：待收回
D_UNKNOWN = "LOCATION_UNKNOWN"

# Reservation item state this module expects (defined in reservation.py;
# duplicated as literals here to avoid a module import dependency).
RES_I_STOCK = "IN_STOCK"
RES_I_TRANSIT = "IN_TRANSIT"
RES_I_RECALL_INSPECT = "RECALL_INSPECT"
RES_I_OUT = "OUT"
RES_I_PICKUP_HELD = "PICKUP_HELD"
RES_I_WALKIN_HELD = "WALKIN_HELD"
TRIP_DEPARTED = "DEPARTED"


def recall_event_body(event_type: str, week: int, ts: int,
                      event_id: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "kind": "recall_event",
        "v": 1,
        "service": RECALL_SERVICE_ID,
        "event_id": event_id or p.new_id("rc-ev-"),
        "type": event_type,
        "week": int(week),
        "ts": int(ts),
    }
    body.update(extra)
    return body


class RecallService:
    """Durable, thread-safe recall backend with a unified ``call`` entry."""

    def __init__(self, state_dir: str | Path, signing_key: KeyPair,
                 issuer_public_hex: str, clock: Any):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key = signing_key
        self.public_hex = signing_key.public_hex
        self.issuer_public_hex = issuer_public_hex
        self.clock = clock

        # Duck-typed collaborators wired by World.build_world / restart.
        self.issuer: Any = None
        self.exchange: Any = None
        self.reservation: Any = None
        self.lockers: Dict[str, Any] = {}

        self._lock = threading.RLock()
        self.state_path = self.dir / "recall_state.json"
        self.events_path = self.dir / "events.jsonl"
        self.key_path = self.dir / "key.json"

        atomic_write_json(self.key_path, {
            "service": RECALL_SERVICE_ID,
            "seed_hex": signing_key.seed_hex,
        })

        self._state: Dict[str, Any] = read_json(self.state_path, default=None) or {}
        self._state.setdefault("seq", 0)
        self._state.setdefault("cases", {})          # recall_id -> case
        self._state.setdefault("item_open_case", {})  # item_id -> open recall_id
        self._persist()

        self._idem = IdempotencyStore(self.dir / "requests.json", clock)

    # ------------------------------------------------------------- restart
    @classmethod
    def restart(cls, state_dir: str | Path, issuer_public_hex: str,
                clock: Any) -> "RecallService":
        key_doc = read_json(Path(state_dir) / "key.json")
        if not key_doc or "seed_hex" not in key_doc:
            raise FileNotFoundError(f"no persisted recall key in {state_dir}")
        key = KeyPair.from_seed_hex(key_doc["seed_hex"])
        return cls(state_dir, key, issuer_public_hex, clock)

    def attach(self, issuer: Any = None, exchange: Any = None,
               reservation: Any = None, lockers: Optional[Dict[str, Any]] = None) -> None:
        if issuer is not None:
            self.issuer = issuer
        if exchange is not None:
            self.exchange = exchange
        if reservation is not None:
            self.reservation = reservation
        if lockers is not None:
            self.lockers = dict(lockers)

    # ----------------------------------------------------------- persistence
    def _persist(self) -> None:
        atomic_write_json(self.state_path, self._state)

    def _record_event(self, event_type: str, week: Optional[int] = None,
                      **extra: Any) -> str:
        body = recall_event_body(
            event_type,
            week if week is not None else int(getattr(self.clock, "week", 1)),
            self.clock.now(), **extra,
        )
        envelope = seal(body, self.key)
        append_jsonl(self.events_path, envelope)
        return body["event_id"]

    def event_bodies(self) -> List[Dict[str, Any]]:
        bodies = []
        for env in read_jsonl(self.events_path):
            body = open_seal(env, self.public_hex)
            if body is not None:
                bodies.append(body)
        return bodies

    # ------------------------------------------------------------- idempotency
    def _idem_run(self, request_id: Optional[str], op: str, content: Any,
                  fn: Any) -> Dict[str, Any]:
        try:
            result, replayed = self._idem.call(request_id, op, content, fn)
        except RequestConflict as exc:
            return {"ok": False, "reason": p.REQUEST_ID_CONFLICT,
                    "detail": str(exc)}
        if isinstance(result, dict):
            result = dict(result)
            result["replayed"] = replayed
        return result

    # ------------------------------------------------------------------ auth
    def _auth_credential_any_week(self, credential: Any
                                  ) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Verify the original credential signature only.

        Recall queries/returns/replacements explicitly survive week rollover
        and credential revocation: the weekly ticket remains the unguessable
        capability that identifies the anonymous borrowing, and the existing
        return path has never consulted the current week or revocation list.
        """
        cred = open_seal(credential, self.issuer_public_hex)
        if cred is None or cred.get("kind") != "anon_credential":
            return None, {"ok": False, "reason": p.BAD_CREDENTIAL}
        return cred, None

    # ------------------------------------------------------------- resolution
    def _category_of(self, item_id: str) -> Optional[str]:
        if self.reservation is not None:
            item = self.reservation._state["items"].get(item_id)
            if item is not None and item.get("category"):
                return item["category"]
        if self.exchange is not None:
            rec = self.exchange._state["catalog"].get(item_id)
            if rec is not None and rec.get("category"):
                return rec["category"]
        return None

    def _known_item(self, item_id: str) -> bool:
        if self.reservation is not None and item_id in self.reservation._state["items"]:
            return True
        if self.exchange is not None and item_id in self.exchange._state["catalog"]:
            return True
        # A cabinet WAL / issuer ledger footprint proves the physical item
        # exists even if a registry row was not (defensive backstop).
        if self.issuer is not None:
            for rec in self.issuer.all_anonymous_records().values():
                bev = rec.get("borrow_event") or {}
                if bev.get("instrument_id") == item_id:
                    return True
        for locker in self.lockers.values():
            for body in locker.wal_bodies():
                if body.get("instrument_id") == item_id \
                        or body.get("recalled_item_id") == item_id:
                    return True
        return False

    def _wal_latest_for_item(self, item_id: str) -> Optional[Dict[str, Any]]:
        """Latest cabinet WAL fact touching ``item_id`` (append order)."""
        latest: Optional[Dict[str, Any]] = None
        for lid in sorted(self.lockers.keys()):
            locker = self.lockers[lid]
            for body in locker.wal_bodies():
                if body.get("instrument_id") == item_id \
                        or body.get("recalled_item_id") == item_id:
                    latest = body
        return latest

    def _disposition_locked(self, item_id: str) -> Dict[str, Any]:
        """Derive who/what handles the item next from authoritative state.

        The order of sources is deliberate: settled exchange holdings reflect
        *actually received* physical items after swaps; reservation state is
        the stock/transport ledger; cabinet WAL is the crash backstop for
        openings completed but not yet delivered to the desk.
        """
        # 1) Exchange holdings know the real current holder after settled
        #    swaps and recall replacements (actual hand-over wins).
        if self.exchange is not None:
            for tag, h in self.exchange._state["holdings"].items():
                if h.get("item_id") == item_id and h.get("status") == "HELD":
                    return {
                        "kind": D_STUDENT,
                        "next_handler": D_STUDENT,
                        "tag": tag,
                        "week": h.get("week"),
                        "holder_origin": h.get("origin"),
                        "label": "已发给学生（互换/换发后实际持有），待收回",
                    }

        # 2) Reservation stock / transport state.
        res_item = None
        if self.reservation is not None:
            res_item = self.reservation._state["items"].get(item_id)
        if res_item is not None:
            st = res_item.get("state")
            loc = res_item.get("location")
            if st == RES_I_RECALL_INSPECT and loc in p.LOCKER_IDS:
                return {
                    "kind": D_CABINET, "next_handler": D_CABINET,
                    "locker_id": loc,
                    "label": f"故障件已在 {loc} 待检柜，等待检修确认",
                }
            if st == RES_I_STOCK and loc in p.LOCKER_IDS:
                return {
                    "kind": D_CABINET, "next_handler": D_CABINET,
                    "locker_id": loc,
                    "label": f"在柜件：{loc} 待检柜接管",
                }
            if st == RES_I_TRANSIT:
                trip = None
                if self.reservation is not None:
                    trip = self.reservation._state["trips"].get(res_item.get("trip_id"))
                if trip is not None and trip.get("status") == TRIP_DEPARTED:
                    dest = trip.get("destination")
                    return {
                        "kind": D_TRANSIT, "next_handler": D_TRANSIT,
                        "trip_id": trip["trip_id"],
                        "origin": trip.get("origin"),
                        "destination": dest,
                        "depart_slot": trip.get("depart_slot"),
                        "arrive_slot": trip.get("arrive_slot"),
                        "label": (f"在途件：已发车次 {trip['trip_id']} "
                                  f"（{trip.get('origin')}→{dest}），目的柜 {dest}；"
                                  f"目标柜实际收下后直接待检"),
                    }
            if st == RES_I_OUT and res_item.get("held_tag"):
                return {
                    "kind": D_STUDENT, "next_handler": D_STUDENT,
                    "tag": res_item.get("held_tag"),
                    "week": None,
                    "holder_origin": "borrow",
                    "label": "已发给学生，待收回",
                }
            if st in (RES_I_PICKUP_HELD, RES_I_WALKIN_HELD):
                wal = self._wal_latest_for_item(item_id)
                if wal is not None and wal.get("type") == "BORROW":
                    return {
                        "kind": D_STUDENT, "next_handler": D_STUDENT,
                        "tag": wal.get("tag"), "week": wal.get("week"),
                        "borrow_event_id": wal.get("event_id"),
                        "holder_origin": "borrow_in_flight",
                        "label": "开柜事实已落 WAL（可能尚未送达发放处），按已领计，待收回",
                    }
                if loc in p.LOCKER_IDS:
                    return {
                        "kind": D_CABINET, "next_handler": D_CABINET,
                        "locker_id": loc,
                        "label": f"柜端交接窗口中的在柜件：{loc} 待检柜接管",
                    }

        # 3) Issuer anonymous ledger / cabinet WAL backstop.
        if self.issuer is not None:
            for tag, rec in self.issuer.all_anonymous_records().items():
                bev = rec.get("borrow_event") or {}
                rev = rec.get("return_event") or {}
                if bev.get("instrument_id") == item_id and rec.get("state") == "BORROWED":
                    return {
                        "kind": D_STUDENT, "next_handler": D_STUDENT,
                        "tag": tag, "week": rec.get("week"),
                        "borrow_event_id": bev.get("event_id"),
                        "holder_origin": "borrow",
                        "label": "已发给学生（发放处匿名台账），待收回",
                    }
                if rev.get("instrument_id") == item_id:
                    rl = rev.get("locker_id") or rec.get("return_locker")
                    if rl in p.LOCKER_IDS:
                        return {
                            "kind": D_CABINET, "next_handler": D_CABINET,
                            "locker_id": rl,
                            "label": f"已交回 {rl}，实物在收件柜待检",
                        }
        wal = self._wal_latest_for_item(item_id)
        if wal is not None:
            if wal.get("type") == "BORROW":
                return {
                    "kind": D_STUDENT, "next_handler": D_STUDENT,
                    "tag": wal.get("tag"), "week": wal.get("week"),
                    "borrow_event_id": wal.get("event_id"),
                    "holder_origin": "borrow_wal",
                    "label": "柜端 WAL 显示已开柜领出，待收回",
                }
            if wal.get("type") == "RETURN":
                rl = wal.get("locker_id")
                if rl in p.LOCKER_IDS:
                    return {"kind": D_CABINET, "next_handler": D_CABINET,
                            "locker_id": rl,
                            "label": f"RETURN WAL 显示在 {rl} 已交回，待检"}
        return {"kind": D_UNKNOWN, "next_handler": D_UNKNOWN,
                "label": "未能从在柜/在途/借用记录定位该实物，请人工核账"}

    # ------------------------------------------------------------- case views
    def _case_view_locked(self, case: Dict[str, Any]) -> Dict[str, Any]:
        disposition = self._disposition_locked(case["item_id"]) \
            if case["status"] == RC_OPEN else {
                "kind": "CLOSED", "next_handler": "NONE",
                "label": "召回已闭环：检修完成并已在原接管柜恢复可用",
                "restored_locker": (case.get("repair") or {}).get("restored_locker"),
            }
        return {
            "recall_id": case["recall_id"],
            "seq": int(case["seq"]),
            "item_id": case["item_id"],
            "category": case.get("category"),
            "reason": case["reason"],
            "registered_at": case.get("registered_at"),
            "registered_week": case.get("registered_week"),
            "status": case["status"],
            "phase": (
                "CLOSED" if case["status"] == RC_CLOSED
                else {D_CABINET: "INSPECT_PENDING", D_TRANSIT: "IN_TRANSIT",
                      D_STUDENT: "AWAITING_RETURN"}.get(disposition["kind"], "LOCATING")
            ),
            "disposition": disposition,
            "inspect_locker": disposition.get("locker_id")
                if disposition.get("kind") == D_CABINET else case.get("inspect_locker"),
            "registered_disposition": copy.deepcopy(case.get("registered_disposition")),
            "invalidated_plans": copy.deepcopy(case.get("invalidated_plans") or []),
            "reservation_replan": copy.deepcopy(case.get("reservation_replan")),
            "replacements": copy.deepcopy(case.get("replacements") or []),
            "repair": copy.deepcopy(case.get("repair")),
            "history": copy.deepcopy(case.get("history") or []),
        }

    def get_case(self, recall_id: str) -> Dict[str, Any]:
        with self._lock:
            case = self._state["cases"].get(recall_id)
            if case is None:
                return {"ok": False, "reason": p.UNKNOWN_RECALL, "recall_id": recall_id}
            return {"ok": True, "recall": self._case_view_locked(case)}

    def list_cases(self, status: Optional[str] = None,
                   item_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            views = []
            for case in sorted(self._state["cases"].values(),
                               key=lambda c: (int(c["seq"]), c["recall_id"])):
                if status is not None and case["status"] != status:
                    continue
                if item_id is not None and case["item_id"] != item_id:
                    continue
                views.append(self._case_view_locked(case))
            counts = {"open": 0, "closed": 0}
            for c in self._state["cases"].values():
                counts["closed" if c["status"] == RC_CLOSED else "open"] += 1
            return {"ok": True, "cases": views, "counts": counts}

    def board(self) -> Dict[str, Any]:
        """Teller/school board: every recall and its next handler."""
        with self._lock:
            cases = [self._case_view_locked(c) for c in
                     sorted(self._state["cases"].values(),
                            key=lambda c: (int(c["seq"]), c["recall_id"]))]
            grouped = {D_CABINET: [], D_TRANSIT: [], D_STUDENT: [], D_UNKNOWN: [],
                       "CLOSED": []}
            for view in cases:
                key = view["disposition"]["kind"]
                grouped.setdefault(key, []).append(view["recall_id"])
            blocked_items = sorted(self._state["item_open_case"].keys())
            return {
                "ok": True,
                "week": int(getattr(self.clock, "week", 1)),
                "cases": cases,
                "grouped_recall_ids": grouped,
                "open_recall_item_ids": blocked_items,
                "counts": {
                    "cases": len(cases),
                    "open": sum(1 for c in self._state["cases"].values()
                                if c["status"] == RC_OPEN),
                    "closed": sum(1 for c in self._state["cases"].values()
                                  if c["status"] == RC_CLOSED),
                    "cabinet_pending_inspection": len(grouped.get(D_CABINET, [])),
                    "in_transit": len(grouped.get(D_TRANSIT, [])),
                    "awaiting_student_return": len(grouped.get(D_STUDENT, [])),
                },
            }

    def admin_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "week": int(getattr(self.clock, "week", 1)),
                "seq": int(self._state["seq"]),
                "cases": copy.deepcopy(self._state["cases"]),
                "item_open_case": copy.deepcopy(self._state["item_open_case"]),
            }

    def is_item_blocked(self, item_id: str) -> bool:
        """Data-marker style query used by tests/coordinators."""
        with self._lock:
            return item_id in self._state["item_open_case"]

    # ------------------------------------------------------------- registration
    def register_recall(self, item_id: Any, reason: Any,
                        request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"item_id": item_id, "reason": reason}
        return self._idem_run(
            request_id, "register_recall", content,
            lambda: self._register_locked(item_id, reason),
        )

    def _register_locked(self, item_id: Any, reason: Any) -> Dict[str, Any]:
        with self._lock:
            if not isinstance(item_id, str) or not item_id.strip():
                return {"ok": False, "reason": p.MISSING_ITEM_ID}
            item_id = item_id.strip()
            if not isinstance(reason, str) or not reason.strip():
                return {"ok": False, "reason": p.RECALL_REASON_REQUIRED}
            reason = reason.strip()

            if not self._known_item(item_id):
                return {"ok": False, "reason": p.RECALL_ITEM_UNKNOWN,
                        "item_id": item_id}
            category = self._category_of(item_id)
            if not category:
                return {"ok": False, "reason": p.RECALL_ITEM_UNCATEGORIZED,
                        "item_id": item_id,
                        "hint": "register the item category in inventory/catalog first"}

            existing_rc = self._state["item_open_case"].get(item_id)
            if existing_rc is not None:
                existing = self._state["cases"].get(existing_rc)
                if existing is not None and existing["status"] == RC_OPEN:
                    return {"ok": False, "reason": p.RECALL_OPEN_EXISTS,
                            "item_id": item_id, "recall_id": existing_rc}

            registered_disposition = self._disposition_locked(item_id)

            # Allocate the recall number first so every neighbouring store can
            # stamp the same case id on its blocking/quarantine marker.
            self._state["seq"] += 1
            seq = int(self._state["seq"])
            recall_id = p.new_id("recall-")
            now = self.clock.now()

            # 1) Exchange side: catalog marker + invalidate every pending ring
            #    that contains the item (as give or receive).  Other members'
            #    PENDING intents are freed to ACTIVE by the existing cascade.
            exchange_info: Dict[str, Any] = {"marker": False,
                                             "invalidated_plans": []}
            if self.exchange is not None:
                exchange_info = self.exchange.apply_recall_marker(
                    item_id, recall_id, reason,
                )

            # 2) Reservation side: marker the item, pull it from every
            #    un-departed planned load, quarantine in-cabinet stock and
            #    run the existing acceptance-order protection replan.
            reservation_info: Dict[str, Any] = {}
            if self.reservation is not None:
                reservation_info = self.reservation.apply_recall_registration(
                    item_id, recall_id, reason,
                )
                if reservation_info.get("ok") is False:
                    # Reservation rejected the application; no case is created
                    # and the exchange marker is rolled back below.
                    if self.exchange is not None:
                        self.exchange.clear_recall_marker(item_id, recall_id)
                    return reservation_info

            # 3) Create the recall case.
            case = {
                "recall_id": recall_id,
                "seq": seq,
                "item_id": item_id,
                "category": category,
                "reason": reason,
                "week": int(getattr(self.clock, "week", 1)),
                "registered_at": now,
                "registered_week": int(getattr(self.clock, "week", 1)),
                "status": RC_OPEN,
                "registered_disposition": registered_disposition,
                "inspect_locker": (registered_disposition.get("locker_id")
                                   if registered_disposition["kind"] == D_CABINET
                                   else None),
                "invalidated_plans": exchange_info.get("invalidated_plans", []),
                "reservation_replan": reservation_info.get("replan"),
                "reservation_effect": {
                    "item_state": reservation_info.get("item_state"),
                    "location": reservation_info.get("location"),
                    "removed_from_trips": reservation_info.get("removed_from_trips", []),
                },
                "replacements": [],
                "repair": None,
                "history": [
                    {"at": now, "event": "RECALL_REGISTERED",
                     "reason": reason,
                     "disposition": registered_disposition},
                ],
            }
            self._state["cases"][recall_id] = case
            self._state["item_open_case"][item_id] = recall_id

            self._persist()
            self._record_event(
                "RECALL_REGISTERED", recall_id=recall_id, seq=seq,
                item_id=item_id, category=category, reason=reason,
                disposition=registered_disposition,
                invalidated_plans=[s["plan_id"]
                                   for s in case["invalidated_plans"]],
                removed_from_trips=case["reservation_effect"]["removed_from_trips"],
                replan_kept=(case["reservation_replan"] or {}).get("kept_order_ids"),
                replan_unfulfillable=[u["order_id"]
                                      for u in (case["reservation_replan"] or {})
                                      .get("unfulfillable", [])],
            )
            view = self._case_view_locked(case)
            return {"ok": True, "recall": view, "recall_id": recall_id,
                    "exchange": exchange_info, "reservation": reservation_info}

    # ------------------------------------------------------------- repair
    def complete_repair(self, recall_id: Any,
                        request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"recall_id": recall_id}
        return self._idem_run(
            request_id, "complete_repair", content,
            lambda: self._complete_repair_locked(recall_id),
        )

    def _complete_repair_locked(self, recall_id: Any) -> Dict[str, Any]:
        with self._lock:
            if not isinstance(recall_id, str) or not recall_id.strip():
                return {"ok": False, "reason": p.UNKNOWN_RECALL}
            case = self._state["cases"].get(recall_id)
            if case is None:
                return {"ok": False, "reason": p.UNKNOWN_RECALL,
                        "recall_id": recall_id}
            if case["status"] == RC_CLOSED:
                return {"ok": False, "reason": p.RECALL_CASE_CLOSED,
                        "recall_id": recall_id,
                        "repair": case.get("repair")}

            item_id = case["item_id"]
            # The mandatory takeover gate: the faulty physical item must be
            # sitting in a cabinet's recall-inspection state under THIS recall.
            take_over: Optional[Dict[str, Any]] = None
            if self.reservation is not None:
                item = self.reservation._state["items"].get(item_id)
                if item is not None:
                    if item.get("recall_id") != recall_id \
                            or item.get("state") != RES_I_RECALL_INSPECT \
                            or item.get("location") not in p.LOCKER_IDS:
                        take_over = None
                    else:
                        take_over = {"locker_id": item["location"]}
            if take_over is None:
                disp = self._disposition_locked(item_id)
                return {"ok": False, "reason": p.RECALL_NOT_TAKEN_OVER,
                        "recall_id": recall_id, "item_id": item_id,
                        "disposition": disp,
                        "detail": "实物尚未实际接管到柜（仍在学生手上或在途），不能确认检修完成"}

            locker_id = take_over["locker_id"]
            if self.reservation is not None:
                restored = self.reservation.complete_recall_repair(
                    item_id, recall_id, locker_id=locker_id,
                )
                if not restored.get("ok"):
                    return restored
            if self.exchange is not None:
                self.exchange.clear_recall_marker(item_id, recall_id)

            now = self.clock.now()
            case["status"] = RC_CLOSED
            case["repair"] = {
                "confirmed_at": now,
                "request_id": None,
                "restored_locker": locker_id,
                "action": "REPAIR_CONFIRMED_BY_TELLER",
            }
            case["history"].append({
                "at": now, "event": "REPAIR_CONFIRMED",
                "locker_id": locker_id,
                "note": "检修完成，该件在该柜恢复可用；可再次召回",
            })
            self._state["item_open_case"].pop(item_id, None)
            self._persist()
            self._record_event(
                "RECALL_REPAIR_CONFIRMED", recall_id=recall_id,
                item_id=item_id, restored_locker=locker_id,
            )
            return {"ok": True, "recall_id": recall_id, "status": RC_CLOSED,
                    "item_id": item_id, "restored_locker": locker_id,
                    "recall": self._case_view_locked(case)}

    # ------------------------------------------------------------- replacement
    def replace_issue(self, credential: Dict[str, Any], locker_id: str,
                      presented_item_id: str,
                      request_id: Optional[str] = None) -> Dict[str, Any]:
        """Backend-entry replacement (service-side idempotent ledger)."""
        content = {"credential": credential, "locker_id": locker_id,
                   "presented_item_id": presented_item_id}
        return self._idem_run(
            request_id, "replace_issue", content,
            lambda: self._replace_issue_locked(
                credential, locker_id, presented_item_id),
        )

    def replace_issue_once(self, credential: Dict[str, Any], locker_id: str,
                           presented_item_id: str) -> Dict[str, Any]:
        """Core replacement transaction for a cabinet endpoint that owns its
        own request-id ledger (``Locker.recall_replace``)."""
        return self._replace_issue_locked(
            credential, locker_id, presented_item_id)

    def _replace_issue_locked(self, credential: Any, locker_id: Any,
                              presented_item_id: Any) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential_any_week(credential)
            if err is not None:
                return err
            assert cred is not None
            tag = cred["tag"]
            week = int(cred.get("week", 1))

            if locker_id not in p.LOCKER_IDS:
                return {"ok": False, "reason": p.RECALL_BAD_LOCKER,
                        "locker_id": locker_id}
            if not isinstance(presented_item_id, str) or not presented_item_id.strip():
                return {"ok": False, "reason": p.MISSING_ITEM_ID}
            presented = presented_item_id.strip()

            # The original borrowing must still be open (not normally returned
            # and refunded yet).  The ledger is tag-keyed and survives
            # revocation / week rollover by design.
            rec = self.issuer.get_record(tag) if self.issuer is not None else None
            if rec is None:
                return {"ok": False, "reason": p.RECALL_BORROW_NOT_FOUND, "tag": tag}
            if rec.get("state") == "RETURNED":
                return {"ok": False, "reason": p.ALREADY_RETURNED, "tag": tag}

            # Current due item = actual item in hand: exchange holding (which
            # accounts for settled swaps and earlier replacements) first, then
            # the original pickup in the Issuer anonymous ledger.
            current_due: Optional[str] = None
            due_category: Optional[str] = None
            if self.exchange is not None:
                due = self.exchange.current_due_item(tag)
                if due.get("ok"):
                    current_due = due.get("item_id")
                    due_category = due.get("category")
            if current_due is None:
                current_due = (rec.get("borrow_event") or {}).get("instrument_id")
                due_category = self._category_of(current_due) if current_due else None
            if not current_due:
                return {"ok": False, "reason": p.NO_BORROW_RECORD, "tag": tag}

            if presented != current_due:
                return {
                    "ok": False,
                    "reason": p.RECALL_ITEM_NOT_CURRENT_DUE,
                    "tag": tag,
                    "expected_item_id": current_due,
                    "presented_item_id": presented,
                    "detail": "交回的不是该借用当前应还（含已成交互换实际到手）的编号",
                }

            recall_id = self._state["item_open_case"].get(presented)
            case = self._state["cases"].get(recall_id) if recall_id else None
            if case is None or case["status"] != RC_OPEN:
                return {"ok": False, "reason": p.RECALL_ITEM_NOT_RECALLED,
                        "presented_item_id": presented,
                        "current_due_item_id": current_due}

            category = case.get("category") or due_category or self._category_of(presented)
            if not category:
                return {"ok": False, "reason": p.RECALL_ITEM_UNCATEGORIZED,
                        "item_id": presented}

            # One atomic reservation transaction: choose the lex-smallest
            # same-category, really-in-stock item at THIS cabinet whose removal
            # preserves every ACTIVE reservation; commit the replacement out to
            # the tag and quarantine the handed-back faulty item at this cabinet.
            # On no candidate / feasibility failure NOTHING changes.
            if self.reservation is None:
                return {"ok": False, "reason": p.RECALL_INTERNAL_ERROR,
                        "detail": "reservation service not attached"}
            commit = self.reservation.recall_replace_commit(
                category=category, locker_id=locker_id, tag=tag,
                recall_id=recall_id, old_item_id=presented,
            )
            if not commit.get("ok"):
                return commit

            new_item = commit["item_id"]

            # Move the anonymous borrowing's due item to the replacement while
            # preserving the original pickup / swap history inside the holding.
            if self.exchange is not None:
                moved = self.exchange.apply_recall_replacement(
                    tag=tag, old_item_id=presented, new_item_id=new_item,
                    recall_id=recall_id, category=commit.get("category") or category,
                )
                if not moved.get("ok"):
                    # Validation above made this unreachable in a single
                    # consistent world; surface rather than silently diverge.
                    return {"ok": False, "reason": p.RECALL_INTERNAL_ERROR,
                            "detail": f"holding move failed: {moved}",
                            "reservation_commit": commit}

            now = self.clock.now()
            rep = {
                "at": now,
                "week": week,
                "locker_id": locker_id,
                "tag": tag,
                "recall_id": recall_id,
                "old_item_id": presented,
                "new_item_id": new_item,
                "new_category": commit.get("category") or category,
                "candidates": commit.get("candidates", []),
                "chosen_lex": new_item,
                "preserved_orders": commit.get("preserved_orders", []),
                "wal_event_id": None,
            }
            case.setdefault("replacements", []).append(rep)
            case["history"].append({
                "at": now, "event": "REPLACEMENT_ISSUED",
                "locker_id": locker_id, "old_item_id": presented,
                "new_item_id": new_item,
            })
            if case.get("inspect_locker") is None:
                case["inspect_locker"] = locker_id
            self._persist()
            ev_id = self._record_event(
                "RECALL_REPLACEMENT", recall_id=recall_id, tag=tag,
                week=week, locker_id=locker_id,
                old_item_id=presented, new_item_id=new_item,
                candidates=commit.get("candidates", []),
                preserved_orders=commit.get("preserved_orders", []),
            )
            return {
                "ok": True,
                "replaced": True,
                "recall_id": recall_id,
                "locker_id": locker_id,
                "tag": tag,
                "week": week,
                "category": commit.get("category") or category,
                "returned_item_id": presented,
                "replacement_item_id": new_item,
                "candidates": commit.get("candidates", []),
                "preserved_orders": commit.get("preserved_orders", []),
                "deposit_settled": False,
                "refund_receipt": None,
                "no_new_qualification": True,
                "recall_event_id": ev_id,
                "case": self._case_view_locked(case),
            }

    # ------------------------------------------------------------- student view
    def _wal_borrows_for_tag(self, tag: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for lid in sorted(self.lockers.keys()):
            for body in self.lockers[lid].wal_bodies():
                if body.get("type") == "BORROW" and body.get("tag") == tag:
                    out.append(body)
        return out

    def _returned_item_ids_for_tag(self, tag: str,
                                   rec: Optional[Dict[str, Any]]) -> set:
        returned = set()
        if rec is not None and rec.get("return_event"):
            iid = rec["return_event"].get("instrument_id")
            if iid:
                returned.add(iid)
        for locker in self.lockers.values():
            for body in locker.wal_bodies():
                if body.get("type") == "RETURN" and body.get("tag") == tag \
                        and body.get("instrument_id"):
                    returned.add(body["instrument_id"])
        return returned

    def _current_due_for_tag_locked(self, tag: str,
                                    rec: Optional[Dict[str, Any]],
                                    holding: Optional[Dict[str, Any]]) -> Optional[str]:
        """Resolve the physical item this credential's borrowing currently owes.

        Sources in authority order: exchange holding (swap/replacement aware),
        Issuer anonymous ledger BORROWED record, reservation OUT/held record
        (covers an opening completed at the cabinet but not yet delivered),
        and finally the cabinet WAL BORROW fact excluding items with a later
        RETURN.
        """
        if holding is not None and holding.get("status") == "HELD":
            return holding.get("item_id")
        if rec is not None and rec.get("state") == "BORROWED":
            return (rec.get("borrow_event") or {}).get("instrument_id")
        if self.reservation is not None:
            for iid, it in self.reservation._state["items"].items():
                if it.get("held_tag") == tag \
                        and it.get("state") in (RES_I_OUT, RES_I_PICKUP_HELD,
                                                RES_I_WALKIN_HELD):
                    return iid
        returned = self._returned_item_ids_for_tag(tag, rec)
        due = None
        for body in self._wal_borrows_for_tag(tag):
            iid = body.get("instrument_id")
            if iid and iid not in returned:
                due = iid
        return due

    def _tag_history_locked(self, tag: str, rec: Optional[Dict[str, Any]],
                            holding: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        history: List[Dict[str, Any]] = []
        if rec is not None and rec.get("borrow_event"):
            bev = rec["borrow_event"]
            history.append({
                "action": "BORROW", "at": bev.get("ts"),
                "event_id": bev.get("event_id"),
                "item_id": bev.get("instrument_id"),
                "locker_id": bev.get("locker_id"),
                "week": bev.get("week"),
            })
        elif rec is None:
            # Opening completed at a cabinet but its event has not reached the
            # Issuer yet: the signed WAL is the durable borrow history.
            for bev in self._wal_borrows_for_tag(tag):
                history.append({
                    "action": "BORROW", "at": bev.get("ts"),
                    "event_id": bev.get("event_id"),
                    "item_id": bev.get("instrument_id"),
                    "locker_id": bev.get("locker_id"),
                    "week": bev.get("week"),
                    "wal_only": True,
                })
        if self.exchange is not None:
            history.extend(self.exchange.tag_history(tag))
        for case in self._state["cases"].values():
            for rep in case.get("replacements") or []:
                if rep.get("tag") == tag:
                    history.append({
                        "action": "RECALL_REPLACEMENT", "at": rep.get("at"),
                        "recall_id": case["recall_id"],
                        "returned_item_id": rep.get("old_item_id"),
                        "received_item_id": rep.get("new_item_id"),
                        "locker_id": rep.get("locker_id"),
                    })
        if rec is not None and rec.get("return_event"):
            rev = rec["return_event"]
            history.append({
                "action": "RETURN", "at": rev.get("ts"),
                "event_id": rev.get("event_id"),
                "item_id": rev.get("instrument_id"),
                "locker_id": rev.get("locker_id"),
            })
        history.sort(key=lambda h: (h.get("at") is None, h.get("at") or 0))
        return history

    def student_query(self, credential: Dict[str, Any]) -> Dict[str, Any]:
        """Private projection for the holder of one original credential.

        Works for old-week / revoked credentials: only the Issuer signature is
        checked.  The student sees only their own borrowing chain and the
        recall cases touching the item they actually owe (swap/replacement
        aware) plus the disposition results of those cases.
        """
        with self._lock:
            cred, err = self._auth_credential_any_week(credential)
            if err is not None:
                return err
            assert cred is not None
            tag = cred["tag"]
            cred_week = int(cred.get("week", 1))

            rec = self.issuer.get_record(tag) if self.issuer is not None else None
            holding = self.exchange.get_holding(tag) if self.exchange is not None else None
            current_due = self._current_due_for_tag_locked(tag, rec, holding)

            returned_ids = self._returned_item_ids_for_tag(tag, rec)

            visible: List[Dict[str, Any]] = []
            for case in sorted(self._state["cases"].values(),
                               key=lambda c: (int(c["seq"]), c["recall_id"])):
                cid = case["recall_id"]
                rep_for_tag = next(
                    (r for r in (case.get("replacements") or []) if r.get("tag") == tag),
                    None,
                )
                disp = self._case_view_locked(case)["disposition"]
                live_holder_tag = disp.get("tag") if disp.get("kind") == D_STUDENT else None
                # A case belongs to this credential's private view when the
                # recalled item is currently owed, was replaced under this tag,
                # is live-held by this tag (e.g. an un-delivered opening), or
                # was handed back through THIS borrowing's original return.
                returned_by_this_tag = case["item_id"] in returned_ids
                associated = (
                    case["item_id"] == current_due
                    or rep_for_tag is not None
                    or live_holder_tag == tag
                    or returned_by_this_tag
                )
                if not associated:
                    continue

                in_hand = case["status"] == RC_OPEN and case["item_id"] == current_due
                if in_hand:
                    my_action = "AWAITING_RETURN"
                    my_action_text = "你手上的这件实物正在召回：请凭本凭据到任一试点柜交回（可普通归还并走原退款，或办理同品类换发）"
                elif rep_for_tag is not None:
                    my_action = "REPLACED"
                    my_action_text = (f"故障件 {case['item_id']} 已在 {rep_for_tag.get('locker_id')} "
                                     f"交回待检，你已换得 {rep_for_tag.get('new_item_id')} 并继续使用；"
                                     f"随后按新编号凭本凭据归还，仍只结算原借用一次退款")
                elif case["status"] == RC_CLOSED:
                    my_action = "REPAIRED_CLOSED"
                    my_action_text = f"召回件 {case['item_id']} 已检修完成并在 { (case.get('repair') or {}).get('restored_locker') } 恢复可用"
                elif disp.get("kind") == D_CABINET:
                    my_action = "RETURNED_TO_INSPECTION"
                    my_action_text = f"召回件已交回并在 {disp.get('locker_id')} 待检；原借用按原流程结清/退款"
                elif disp.get("kind") == D_TRANSIT:
                    my_action = "IN_TRANSIT"
                    my_action_text = f"该召回件在途（车次 {disp.get('trip_id')}），到目的柜后直接待检"
                else:
                    my_action = "OTHER"
                    my_action_text = "召回进展以柜员看板为准"

                visible.append({
                    "recall_id": cid,
                    "item_id": case["item_id"],
                    "category": case.get("category"),
                    "reason": case["reason"],
                    "status": case["status"],
                    "in_hand": bool(in_hand),
                    "my_action": my_action,
                    "my_action_text": my_action_text,
                    "disposition": disp,
                    "replacement": copy.deepcopy(rep_for_tag),
                    "registered_at": case.get("registered_at"),
                })

            borrowing = None
            wal_borrows = self._wal_borrows_for_tag(tag)
            wal_original = wal_borrows[-1].get("instrument_id") if wal_borrows else None
            if rec is not None or holding is not None or wal_borrows:
                original_item = (holding or {}).get("original_item_id") \
                    or ((rec or {}).get("borrow_event") or {}).get("instrument_id") \
                    or wal_original
                original_locker = ((rec or {}).get("borrow_event") or {}).get("locker_id") \
                    or (wal_borrows[-1].get("locker_id") if wal_borrows else None)
                borrowing = {
                    "tag_week": cred_week,
                    "ledger_state": rec.get("state") if rec else None,
                    "issuer_ledger_delivered": rec is not None,
                    "original_item_id": original_item,
                    "original_borrow_locker": original_locker,
                    "current_due_item_id": current_due,
                    "current_due_category": (holding or {}).get("category")
                        or (self._category_of(current_due) if current_due else None),
                    "holding_origin": (holding or {}).get("origin"),
                    "history": self._tag_history_locked(tag, rec, holding),
                }

            return {
                "ok": True,
                "credential_week": cred_week,
                "week_still_current": cred_week == int(getattr(self.clock, "week", cred_week)),
                "borrowing": borrowing,
                "recalls": visible,
                "has_recalled_item_in_hand": any(r["in_hand"] for r in visible),
            }

    # ------------------------------------------------------------- restart sync
    def reconcile_with_lockers(self) -> Dict[str, Any]:
        """Converge recall projections with durable cabinet WAL facts.

        Projections are derived, so this mainly reports recovered hand-over
        facts and never mutates closed cases (a late old report cannot overwrite
        a later repair/handover).
        """
        with self._lock:
            replace_events: List[Dict[str, Any]] = []
            for lid, locker in sorted(self.lockers.items()):
                for body in locker.wal_bodies():
                    if body.get("type") == "RECALL_REPLACE":
                        replace_events.append({
                            "locker_id": lid,
                            "event_id": body.get("event_id"),
                            "request_id": body.get("request_id"),
                            "recall_id": body.get("recall_id"),
                            "old_item_id": body.get("recalled_item_id"),
                            "new_item_id": body.get("instrument_id"),
                            "tag": body.get("tag"),
                        })
            open_cases = [c["recall_id"] for c in self._state["cases"].values()
                          if c["status"] == RC_OPEN]
            self._persist()
            self._record_event("RECALL_RECONCILE",
                              replace_events=replace_events, open_cases=open_cases)
            return {"ok": True, "recall_replace_wal_events": replace_events,
                    "open_case_ids": open_cases}

    # ------------------------------------------------------- unified entry
    def call(self, request: Any) -> Dict[str, Any]:
        """HTTP-isomorphic backend entry: ``{"op": ..., "request_id": ...}``."""
        if not isinstance(request, dict):
            return {"ok": False, "reason": p.BAD_REQUEST}
        op = request.get("op")
        rid = request.get("request_id")
        try:
            if op == "register_recall":
                return self.register_recall(
                    request.get("item_id"), request.get("reason"), rid)
            if op == "complete_repair":
                return self.complete_repair(request.get("recall_id"), rid)
            if op == "replace_issue":
                return self.replace_issue(
                    request.get("credential"), request.get("locker_id"),
                    request.get("presented_item_id"), rid)
            if op == "student_query":
                return self.student_query(request.get("credential"))
            if op == "get_case":
                return self.get_case(request.get("recall_id"))
            if op == "list_cases":
                return self.list_cases(request.get("status"), request.get("item_id"))
            if op == "board":
                return self.board()
            if op == "admin_snapshot":
                return self.admin_snapshot()
            if op == "reconcile":
                return self.reconcile_with_lockers()
            return {"ok": False, "reason": p.RECALL_UNKNOWN_OP, "op": op}
        except Exception as exc:  # the entry always returns a result dict
            return {
                "ok": False,
                "reason": p.RECALL_INTERNAL_ERROR,
                "detail": f"{type(exc).__name__}: {exc}",
            }
