"""预约备货服务 (Reservation & Stock-Prepositioning Service).

This service sits beside the existing anonymous borrowing simulation and the
exchange subsystem and implements the rehearsal-reservation flow:

* The school pilot enters the physical instruments currently **in stock** at
  the two cabinets (id + category + cabinet) and this week's scheduled
  transport trips (origin, destination, departure slot, planned arrival slot,
  shared capacity in pieces).
* A student authenticates with their own still-usable current-week anonymous
  credential (the same sealed ``anon_credential`` the lockers verify), chooses
  a target cabinet, a category and a pickup slot that has not started.  Each
  credential has at most one live order.
* A new order is accepted **only** when a concrete stock-preparation
  arrangement exists for *all* currently valid orders together with the new
  one.  The planner is an exact deterministic backtracking solver over a
  time-expanded transport graph: registered in-stock items are free resources,
  scheduled trips are capacitated directed edges (categories share capacity),
  and already-departed trips are fixed legs whose manifests continue exactly
  as the occurred transport dictates.  Same-slot arrival/downstream departure
  is allowed for scheduling; the cabinet state machine still requires an
  explicit receive before handover or re-loading.
* Before departure a trip's loading list is the replannable arrangement; at
  ``depart_trip`` the whole confirmed list becomes the fixed manifest and the
  items leave the origin cabinet.  The destination must ``receive_trip`` once
  before those items become stock there (hand-out or next loading).  A trip is
  departed/received at most once.
* Slot advance expires orders past their pickup slot and marks un-departed
  trips whose departure slot has passed as MISSED.  Trip cancellation before
  departure, missed departure and a later ETA for a departed-but-unreceived
  trip all trigger a fresh replan with the mandated greedy protection in
  acceptance (``seq``) order: an order is kept iff a feasible arrangement
  still exists jointly with the already-kept orders; the rest are marked
  ``UNFULFILLABLE`` with a notice visible to their owner.
* Overdue incoming items (``now > planned arrival`` and not received and no
  newer ETA) are excluded from the planner until a new ETA is registered or
  the trip is received.
* Successful reserved pickup reuses the existing Verifier tag CAS (anti-double
  claim) and the signed locker WAL/reconciliation path; the credential is only
  consumed after the reserved item is confirmed physically in the target
  cabinet, so a "goods still in transit" failure never burns the weekly ticket.
* Returns put the actual returned item id into the receiving cabinet's stock
  (including items that reached the student through a swap).

All mutating backend entries are request-id idempotent via
:class:`anonlocker.idempotency.IdempotencyStore`; the unified
:meth:`ReservationService.call` dispatcher is the HTTP-isomorphic backend
entry.  The service stores only the credential pseudonym ``tag``, physical
item/trip/order ids and slots -- never a student id, deposit or payment token.
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import protocol as p
from .codec import open_seal, seal
from .ed25519 import KeyPair
from .idempotency import IdempotencyStore, RequestConflict
from .storage import append_jsonl, atomic_write_json, read_json, read_jsonl

RESERVATION_SERVICE_ID = "reservation-main"

# Order lifecycle
O_ACTIVE = "ACTIVE"
O_FULFILLED = "FULFILLED"
O_CANCELLED = "CANCELLED"
O_EXPIRED = "EXPIRED"
O_UNFULFILLABLE = "UNFULFILLABLE"

# Physical item location state
I_STOCK = "IN_STOCK"            # sitting in a cabinet (item["location"] = locker)
I_TRANSIT = "IN_TRANSIT"        # on a departed trip (item["trip_id"])
I_PICKUP_HELD = "PICKUP_HELD"  # reserved pickup prepared, claim/opening in flight
I_WALKIN_HELD = "WALKIN_HELD"   # walk-in gate selected it, claim/opening in flight
I_OUT = "OUT"                   # handed to a student against a BORROW event
I_RECALL_INSPECT = "RECALL_INSPECT"  # recalled physical item taken into 待检 cabinet

# Trip lifecycle
T_SCHEDULED = "SCHEDULED"
T_DEPARTED = "DEPARTED"
T_RECEIVED = "RECEIVED"
T_CANCELLED = "CANCELLED"
T_MISSED = "MISSED"

# Reason codes (canonical definitions live in anonlocker.protocol).
RESERVATION_UNKNOWN_OP = p.RESERVATION_UNKNOWN_OP
RESERVATION_INTERNAL_ERROR = p.RESERVATION_INTERNAL_ERROR
BAD_SLOT = p.BAD_SLOT
SLOT_NOT_FUTURE = p.SLOT_NOT_FUTURE
UNKNOWN_ORDER = p.UNKNOWN_ORDER
NOT_ORDER_OWNER = p.NOT_ORDER_OWNER
ORDER_EXISTS = p.ORDER_EXISTS
ORDER_NOT_ACTIVE = p.ORDER_NOT_ACTIVE
ORDER_FULFILLED = p.ORDER_FULFILLED
ORDER_EXPIRED = p.ORDER_EXPIRED
CREDENTIAL_ALREADY_USED = p.CREDENTIAL_ALREADY_USED
PICKUP_TOO_EARLY = p.PICKUP_TOO_EARLY
PICKUP_IN_PROGRESS = p.PICKUP_IN_PROGRESS
GOODS_NOT_ARRIVED = p.GOODS_NOT_ARRIVED
ORDER_PLAN_INFEASIBLE = p.ORDER_PLAN_INFEASIBLE
RESERVATION_UNKNOWN_CATEGORY = p.RESERVATION_UNKNOWN_CATEGORY
UNKNOWN_TRIP = p.UNKNOWN_TRIP
TRIP_EXISTS = p.TRIP_EXISTS
TRIP_NOT_SCHEDULED = p.TRIP_NOT_SCHEDULED
TRIP_NOT_DEPARTED = p.TRIP_NOT_DEPARTED
TRIP_ALREADY_DEPARTED = p.TRIP_ALREADY_DEPARTED
TRIP_ALREADY_RECEIVED = p.TRIP_ALREADY_RECEIVED
TRIP_DEPARTURE_WINDOW_PASSED = p.TRIP_DEPARTURE_WINDOW_PASSED
TRIP_CAPACITY_EXCEEDED = p.TRIP_CAPACITY_EXCEEDED
TRIP_LOAD_INVALID = p.TRIP_LOAD_INVALID
TRIP_RECEIPT_MISMATCH = p.TRIP_RECEIPT_MISMATCH
ETA_NOT_LATER = p.ETA_NOT_LATER
INVENTORY_CATEGORY_CONFLICT = p.INVENTORY_CATEGORY_CONFLICT
INVENTORY_LOCATION_CONFLICT = p.INVENTORY_LOCATION_CONFLICT
ORDER_ALREADY_ACTIVE = p.ORDER_ALREADY_ACTIVE
WALKIN_NO_STOCK = p.WALKIN_NO_STOCK
WALKIN_RESERVATION_CONFLICT = p.WALKIN_RESERVATION_CONFLICT


# ---------------------------------------------------------------------------
# Deterministic exact feasibility planner (pure; independently testable)
# ---------------------------------------------------------------------------

def _trip_leg(trip: Dict[str, Any], kind: str) -> Dict[str, Any]:
    return {
        "trip_id": trip["trip_id"],
        "kind": kind,  # "scheduled" (replanable edge) or "fixed" (already sent)
        "origin": trip["origin"],
        "destination": trip["destination"],
        "depart_slot": int(trip["depart_slot"]),
        "arrive_slot": int(trip["arrive_slot"]),
    }


def _extend_routes(loc: str, arrival: Optional[int], legs: List[Dict[str, Any]],
                  trips: Dict[str, Dict[str, Any]], now: int,
                  out: List[Dict[str, Any]]) -> None:
    """Append every time-feasible continuation from ``loc``.

    A scheduled edge may be taken when its origin is ``loc`` and the previous
    leg arrives no later than its departure slot (equality is allowed for
    scheduling; the cabinet still receives before the next loading).
    """
    candidates = [
        t for t in trips.values()
        if t.get("status") == T_SCHEDULED
        and t["origin"] == loc
        and int(t["depart_slot"]) >= int(now)
        and not any(l["trip_id"] == t["trip_id"] for l in legs)
        and (arrival is None or arrival <= int(t["depart_slot"]))
    ]
    candidates.sort(key=lambda t: (int(t["depart_slot"]), t["trip_id"]))
    for t in candidates:
        leg = _trip_leg(t, "scheduled")
        new_legs = legs + [leg]
        out.append({
            "target": t["destination"],
            "legs": new_legs,
            "arrival": int(t["arrive_slot"]),
        })
        _extend_routes(t["destination"], int(t["arrive_slot"]), new_legs,
                       trips, now, out)


def enumerate_item_routes(item: Dict[str, Any],
                          trips: Dict[str, Dict[str, Any]],
                          now: int) -> List[Dict[str, Any]]:
    """All delivery routes one physical item can currently follow.

    Each route is ``{"target": locker_id, "legs": [...], "arrival": slot}``;
    an empty ``legs`` means the item is already in the target cabinet
    (``arrival = -1``).  Overdue fixed shipments without a newer ETA or
    receipt yield no route (the item is not countable stock).
    """
    state = item.get("state")
    routes: List[Dict[str, Any]] = []
    if state == I_STOCK:
        loc = item.get("location")
        if not isinstance(loc, str) or not loc:
            return routes
        routes.append({"target": loc, "legs": [], "arrival": -1})
        _extend_routes(loc, None, [], trips, now, routes)
    elif state == I_TRANSIT:
        trip = trips.get(item.get("trip_id")) if item.get("trip_id") else None
        if trip is None or trip.get("status") != T_DEPARTED:
            return routes
        eff_arrival = int(trip["arrive_slot"])
        if int(now) > eff_arrival:
            # Past the (possibly re-registered) planned arrival and not yet
            # received: excluded until ETA update or actual receipt.
            return routes
        fixed = _trip_leg(trip, "fixed")
        routes.append({
            "target": trip["destination"], "legs": [fixed],
            "arrival": eff_arrival,
        })
        _extend_routes(trip["destination"], eff_arrival, [fixed],
                       trips, now, routes)
    return routes


def solve_arrangement(orders: List[Dict[str, Any]],
                      items: Dict[str, Dict[str, Any]],
                      trips: Dict[str, Dict[str, Any]],
                      now: int) -> Dict[str, Any]:
    """Find a deterministic feasible stock-preparation arrangement.

    ``orders`` are reservation dicts (``order_id, seq, locker_id, category,
    slot``).  Returns ``{"ok": bool, "assignments": {order_id:
    {"item_id", "route"}}, "trip_loads": {trip_id: [item_id]}}``.

    Exact exhaustive backtracking over each order's (item, route) options,
    enforcing distinct physical items and per-trip shared piece capacity.
    Orders are tried in acceptance (``seq``) order; options are ordered by
    fewest legs, earliest arrival, lexicographic item id and route id tuple,
    so the first solution is the canonical deterministic arrangement.
    """
    ordered = sorted(orders, key=lambda o: (int(o["seq"]), str(o["order_id"])))

    options_by_order: Dict[str, List[Dict[str, Any]]] = {}
    for order in ordered:
        opts: List[Dict[str, Any]] = []
        category = order.get("category")
        target = order.get("locker_id")
        slot = int(order["slot"])
        for item_id in sorted(items.keys()):
            item = items[item_id]
            if item.get("category") != category:
                continue
            if item.get("state") not in (I_STOCK, I_TRANSIT):
                continue
            # A recalled item stays on a departed fixed manifest (receipt rules
            # are unchanged) but must never be planned for a new reservation:
            # on receipt it goes straight to recall inspection.
            if item.get("recall_id"):
                continue
            for route in enumerate_item_routes(item, trips, now):
                if route["target"] != target:
                    continue
                if route["arrival"] > slot:
                    continue
                sched_trips = [
                    leg["trip_id"] for leg in route["legs"]
                    if leg["kind"] == "scheduled"
                ]
                opts.append({
                    "item_id": item_id,
                    "route": route["legs"],
                    "sched_trips": sched_trips,
                    "sort_key": (
                        len(route["legs"]),
                        route["arrival"],
                        item_id,
                        tuple(l["trip_id"] for l in route["legs"]),
                    ),
                })
        opts.sort(key=lambda o: o["sort_key"])
        options_by_order[str(order["order_id"])] = opts

    capacity = {
        tid: int(t["capacity"])
        for tid, t in trips.items() if t.get("status") == T_SCHEDULED
    }

    used_items: set[str] = set()
    edge_load: Dict[str, int] = {}
    assignments: Dict[str, Dict[str, Any]] = {}

    def dfs(index: int) -> bool:
        if index == len(ordered):
            return True
        order = ordered[index]
        oid = str(order["order_id"])
        for opt in options_by_order.get(oid, []):
            item_id = opt["item_id"]
            if item_id in used_items:
                continue
            if any(edge_load.get(tid, 0) + 1 > capacity.get(tid, 0)
                   for tid in opt["sched_trips"]):
                continue
            used_items.add(item_id)
            for tid in opt["sched_trips"]:
                edge_load[tid] = edge_load.get(tid, 0) + 1
            assignments[oid] = {"item_id": item_id, "route": opt["route"]}
            if dfs(index + 1):
                return True
            del assignments[oid]
            for tid in opt["sched_trips"]:
                edge_load[tid] -= 1
            used_items.discard(item_id)
        return False

    if not dfs(0):
        return {"ok": False, "assignments": {}, "trip_loads": {}}

    trip_loads: Dict[str, List[str]] = {}
    for order in ordered:
        oid = str(order["order_id"])
        assn = assignments[oid]
        for leg in assn["route"]:
            if leg["kind"] == "scheduled":
                trip_loads.setdefault(leg["trip_id"], []).append(assn["item_id"])
    return {"ok": True, "assignments": assignments, "trip_loads": trip_loads}


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

def reservation_event_body(event_type: str, week: int, ts: int,
                            event_id: Optional[str] = None,
                            **extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "kind": "reservation_event",
        "v": 1,
        "service": RESERVATION_SERVICE_ID,
        "event_id": event_id or p.new_id("rev-evt-"),
        "type": event_type,
        "week": int(week),
        "ts": int(ts),
    }
    body.update(extra)
    return body


class ReservationService:
    """Durable, thread-safe reservation/transport backend with ``call``."""

    def __init__(self, state_dir: str | Path, signing_key: KeyPair,
                 issuer_public_hex: str, clock: Any, verifier: Any = None):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key = signing_key
        self.public_hex = signing_key.public_hex
        self.issuer_public_hex = issuer_public_hex
        self.clock = clock
        self.verifier = verifier
        # Optional recall coordinator (duck-typed).  Recall blocking is carried
        # by the item ``recall_id`` data marker so this module stays source
        # isolated from the recall/issuer/locker modules.
        self.recall: Any = None

        self._lock = threading.RLock()
        self.state_path = self.dir / "reservation_state.json"
        self.events_path = self.dir / "events.jsonl"
        self.key_path = self.dir / "key.json"

        atomic_write_json(self.key_path, {
            "service": RESERVATION_SERVICE_ID,
            "seed_hex": signing_key.seed_hex,
        })

        self._state: Dict[str, Any] = read_json(self.state_path, default=None) or {}
        self._state.setdefault("week", int(clock.week))
        self._state.setdefault("current_slot", 0)
        self._state.setdefault("seq", 0)
        self._state.setdefault("items", {})     # instrument_id -> item record
        self._state.setdefault("trips", {})     # trip_id -> trip record
        self._state.setdefault("orders", {})    # order_id -> order record
        self._state.setdefault("tag_order", {})  # tag -> current/latest order_id
        self._state.setdefault("enabled_lockers", [])
        self._persist()

        self._idem = IdempotencyStore(self.dir / "requests.json", clock)

    # ------------------------------------------------------------- restart
    @classmethod
    def restart(cls, state_dir: str | Path, issuer_public_hex: str,
                clock: Any, verifier: Any = None) -> "ReservationService":
        key_doc = read_json(Path(state_dir) / "key.json")
        if not key_doc or "seed_hex" not in key_doc:
            raise FileNotFoundError(f"no persisted reservation key in {state_dir}")
        key = KeyPair.from_seed_hex(key_doc["seed_hex"])
        return cls(state_dir, key, issuer_public_hex, clock, verifier=verifier)

    def attach_verifier(self, verifier: Any) -> None:
        self.verifier = verifier

    # ----------------------------------------------------------- persistence
    def _persist(self) -> None:
        atomic_write_json(self.state_path, self._state)

    def _record_event(self, event_type: str, **extra: Any) -> str:
        week = int(extra.pop("week", self._state.get("week", self.clock.week)))
        body = reservation_event_body(
            event_type, week, self.clock.now(),
            current_slot=int(self._state["current_slot"]), **extra,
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
    def _auth_credential(self, credential: Any,
                         require_current_week: bool) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        cred = open_seal(credential, self.issuer_public_hex)
        if cred is None or cred.get("kind") != "anon_credential":
            return None, {"ok": False, "reason": p.BAD_CREDENTIAL}
        if require_current_week and int(cred.get("week", -1)) != int(self.clock.week):
            return None, {
                "ok": False,
                "reason": p.WEEK_MISMATCH,
                "detail": f"credential week {cred.get('week')} != current {self.clock.week}",
            }
        return cred, None

    # ------------------------------------------------------ cabinet switch
    def set_library_enabled(self, locker_id: str, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            enabled_set = set(self._state["enabled_lockers"])
            if enabled:
                enabled_set.add(locker_id)
            else:
                enabled_set.discard(locker_id)
            self._state["enabled_lockers"] = sorted(enabled_set)
            self._persist()
            return {"ok": True, "locker_id": locker_id, "enabled": bool(enabled)}

    def is_library_enabled(self, locker_id: str) -> bool:
        with self._lock:
            return locker_id in set(self._state["enabled_lockers"])

    def enabled_lockers(self) -> List[str]:
        with self._lock:
            return list(self._state["enabled_lockers"])

    # ------------------------------------------------------------- inventory
    def register_inventory(self, items: List[Dict[str, Any]],
                           request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"items": [dict(i) for i in (items or [])]}
        return self._idem_run(
            request_id, "register_inventory", content,
            lambda: self._register_inventory_locked(items),
        )

    def _register_inventory_locked(self, items: Any) -> Dict[str, Any]:
        with self._lock:
            if not isinstance(items, list) or not items:
                return {"ok": False, "reason": p.BAD_REQUEST,
                        "detail": "items must be a non-empty list"}
            added: List[str] = []
            upgraded: List[str] = []
            unchanged: List[str] = []
            for raw in items:
                if not isinstance(raw, dict):
                    return {"ok": False, "reason": p.BAD_REQUEST,
                            "detail": f"bad inventory item: {raw!r}"}
                iid = raw.get("instrument_id")
                cat = raw.get("category")
                loc = raw.get("locker_id")
                if not isinstance(iid, str) or not iid.strip():
                    return {"ok": False, "reason": p.BAD_REQUEST,
                            "detail": f"missing instrument_id: {raw!r}"}
                if not isinstance(cat, str) or not cat.strip():
                    return {"ok": False, "reason": p.BAD_REQUEST,
                            "detail": f"missing category for {iid!r}"}
                if loc not in p.LOCKER_IDS:
                    return {"ok": False, "reason": p.UNKNOWN_LOCKER,
                            "detail": f"locker_id must be one of {p.LOCKER_IDS}"}
                iid, cat, loc = iid.strip(), cat.strip(), loc
                old = self._state["items"].get(iid)
                if old is not None:
                    if old.get("category") and old["category"] != cat:
                        return {"ok": False,
                                "reason": INVENTORY_CATEGORY_CONFLICT,
                                "instrument_id": iid,
                                "existing_category": old["category"],
                                "new_category": cat}
                    if old.get("location") and old["location"] != loc \
                            and old.get("state") == I_STOCK \
                            and old.get("registered_via") != "return":
                        return {"ok": False,
                                "reason": INVENTORY_LOCATION_CONFLICT,
                                "instrument_id": iid,
                                "existing_locker": old["location"],
                                "new_locker": loc}
                    if not old.get("category"):
                        old["category"] = cat
                        upgraded.append(iid)
                    unchanged.append(iid)
                    continue
                self._state["items"][iid] = {
                    "instrument_id": iid,
                    "category": cat,
                    "state": I_STOCK,
                    "location": loc,
                    "trip_id": None,
                    "held_tag": None,
                    "hold": None,
                    "registered_at": self.clock.now(),
                    "registered_slot": int(self._state["current_slot"]),
                    "registered_via": "school",
                    "last_return_event_id": None,
                }
                added.append(iid)
            self._persist()
            self._record_event(
                "INVENTORY_REGISTERED", added=added, upgraded=upgraded,
                unchanged=unchanged,
                categories=sorted({i["category"] for i in self._state["items"].values()
                                   if i.get("category")}),
            )
            return {
                "ok": True,
                "inventory_size": len(self._state["items"]),
                "added": added, "upgraded": upgraded, "unchanged": unchanged,
            }

    def inventory(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._state["items"])

    # ---------------------------------------------------------------- trips
    def register_trip(self, trip: Dict[str, Any],
                      request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"trip": dict(trip or {})}
        return self._idem_run(
            request_id, "register_trip", content,
            lambda: self._register_trips_locked([trip]),
        )

    def register_trips(self, trips: List[Dict[str, Any]],
                       request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"trips": [dict(t) for t in (trips or [])]}
        return self._idem_run(
            request_id, "register_trips", content,
            lambda: self._register_trips_locked(trips),
        )

    def _validate_trip_spec(self, raw: Any) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if not isinstance(raw, dict):
            return None, {"ok": False, "reason": p.BAD_REQUEST,
                          "detail": f"bad trip: {raw!r}"}
        origin = raw.get("origin")
        dest = raw.get("destination")
        if origin not in p.LOCKER_IDS or dest not in p.LOCKER_IDS:
            return None, {"ok": False, "reason": p.UNKNOWN_LOCKER,
                          "detail": f"origin/destination must be in {p.LOCKER_IDS}"}
        if origin == dest:
            return None, {"ok": False, "reason": p.BAD_REQUEST,
                          "detail": "trip origin and destination must differ"}
        d, a, cap = raw.get("depart_slot"), raw.get("arrive_slot"), raw.get("capacity")
        if not isinstance(d, int) or isinstance(d, bool) or d < 0:
            return None, {"ok": False, "reason": BAD_SLOT, "detail": "depart_slot must be a non-negative int"}
        if not isinstance(a, int) or isinstance(a, bool) or a < 0:
            return None, {"ok": False, "reason": BAD_SLOT, "detail": "arrive_slot must be a non-negative int"}
        if a <= d:
            return None, {"ok": False, "reason": BAD_SLOT,
                          "detail": "arrive_slot must be later than depart_slot"}
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            return None, {"ok": False, "reason": p.BAD_REQUEST,
                          "detail": "capacity must be a positive int (pieces)"}
        tid = raw.get("trip_id")
        if tid is not None and (not isinstance(tid, str) or not tid.strip()):
            return None, {"ok": False, "reason": p.BAD_REQUEST, "detail": "bad trip_id"}
        return {
            "trip_id": tid.strip() if isinstance(tid, str) and tid.strip() else p.new_id("trp-"),
            "origin": origin, "destination": dest,
            "depart_slot": d, "arrive_slot": a, "capacity": cap,
        }, None

    def _register_trips_locked(self, trips: Any) -> Dict[str, Any]:
        with self._lock:
            if not isinstance(trips, list) or not trips:
                return {"ok": False, "reason": p.BATCH_EMPTY,
                        "detail": "trips must be a non-empty list"}
            specs: List[Dict[str, Any]] = []
            for raw in trips:
                spec, err = self._validate_trip_spec(raw)
                if err is not None:
                    return err
                assert spec is not None
                if spec["trip_id"] in self._state["trips"]:
                    return {"ok": False, "reason": TRIP_EXISTS,
                            "trip_id": spec["trip_id"]}
                specs.append(spec)
            created: List[Dict[str, Any]] = []
            for spec in specs:
                self._state["seq"] += 1
                trip = {
                    "trip_id": spec["trip_id"],
                    "seq": int(self._state["seq"]),
                    "week": int(self._state.get("week", self.clock.week)),
                    "origin": spec["origin"],
                    "destination": spec["destination"],
                    "depart_slot": spec["depart_slot"],
                    "arrive_slot": spec["arrive_slot"],
                    "capacity": spec["capacity"],
                    "status": T_SCHEDULED,
                    "planned_load": [],
                    "manifest": None,
                    "actual_received": None,
                    "departed_at_slot": None,
                    "received_at_slot": None,
                    "departed_at": None,
                    "received_at": None,
                    "cancel_reason": None,
                    "eta_history": [],
                    "created_at": self.clock.now(),
                }
                self._state["trips"][trip["trip_id"]] = trip
                created.append(self._trip_view(trip))
            self._persist()
            self._record_event("TRIPS_REGISTERED", trip_ids=[t["trip_id"] for t in created],
                                specs=[{k: t[k] for k in ("trip_id", "origin", "destination",
                                                          "depart_slot", "arrive_slot", "capacity")}
                                       for t in created])
            return {"ok": True, "trips": created, "count": len(created)}

    # ------------------------------------------------------------- time grid
    def advance_slots(self, slots: int, request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"slots": slots}
        return self._idem_run(
            request_id, "advance_slots", content,
            lambda: self._advance_locked(slots=slots),
        )

    def set_current_slot(self, slot: int, request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"slot": slot}
        return self._idem_run(
            request_id, "set_current_slot", content,
            lambda: self._advance_locked(target=slot),
        )

    def _advance_locked(self, slots: Optional[int] = None,
                        target: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            old = int(self._state["current_slot"])
            if target is not None:
                if not isinstance(target, int) or isinstance(target, bool) or target < 0:
                    return {"ok": False, "reason": BAD_SLOT}
                new = int(target)
            else:
                if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1:
                    return {"ok": False, "reason": BAD_SLOT,
                            "detail": "advance slots must be a positive int"}
                new = old + int(slots)
            if new < old:
                return {"ok": False, "reason": BAD_SLOT,
                        "detail": "slot clock only moves forward"}
            self._state["current_slot"] = new

            expired: List[str] = []
            for order in self._state["orders"].values():
                if order["status"] == O_ACTIVE and int(order["slot"]) < new:
                    order["status"] = O_EXPIRED
                    order["expired_at_slot"] = new
                    order["notice"] = {
                        "kind": "EXPIRED",
                        "message": "预约领用时隙已过，预约释放；已发出的实物仍照常收货",
                        "at_slot": new, "at": self.clock.now(),
                    }
                    order["assigned_item_id"] = None
                    order["route"] = []
                    order["updated_at"] = self.clock.now()
                    expired.append(order["order_id"])
                    self._record_event("ORDER_EXPIRED", order_id=order["order_id"],
                                       tag=order["tag"], slot=order["slot"],
                                       at_slot=new)

            missed: List[str] = []
            for trip in self._state["trips"].values():
                if trip["status"] == T_SCHEDULED and int(trip["depart_slot"]) < new:
                    trip["status"] = T_MISSED
                    trip["cancel_reason"] = "departure_slot_passed"
                    trip["missed_at_slot"] = new
                    missed.append(trip["trip_id"])
                    self._record_event("TRIP_MISSED", trip_id=trip["trip_id"],
                                       depart_slot=trip["depart_slot"], at_slot=new,
                                       planned_load=list(trip.get("planned_load") or []))

            replan = None
            if missed:
                # A departure slot that passed without departure kills the
                # trip: the mandated full protection replan runs.
                replan = self._reprotect_locked("trip_missed")
            elif expired:
                # Passed pickup slots only release those orders.  Regenerate
                # the adjustable arrangement for the survivors when a plan
                # exists, but never mark survivors unfulfillable here: a
                # transient overdue shipment is handled by the mandated
                # ETA-update / receipt replan, not by order expiry.
                self._reapply_survivors_locked()

            self._persist()
            self._record_event("SLOT_ADVANCED", **{"from_slot": old, "to_slot": new},
                               expired_orders=expired, missed_trips=missed,
                               replan=replan)
            return {
                "ok": True, "from_slot": old, "current_slot": new,
                "expired_orders": expired, "missed_trips": missed,
                "replan": replan,
            }

    # ------------------------------------------------------------- planning
    def _solve_active_locked(self, extra_orders: Optional[List[Dict[str, Any]]] = None,
                             items_override: Optional[Dict[str, Dict[str, Any]]] = None
                             ) -> Dict[str, Any]:
        active = [o for o in self._state["orders"].values() if o["status"] == O_ACTIVE]
        if extra_orders:
            active = active + list(extra_orders)
        items = items_override if items_override is not None else self._state["items"]
        return solve_arrangement(active, items, self._state["trips"],
                                 int(self._state["current_slot"]))

    def _apply_arrangement_locked(self, sol: Dict[str, Any],
                                  order_ids: List[str]) -> None:
        for oid, assn in sol["assignments"].items():
            order = self._state["orders"].get(oid)
            if order is None:
                continue
            order["assigned_item_id"] = assn["item_id"]
            order["route"] = assn["route"]
            order["arrangement_slot"] = int(self._state["current_slot"])
            order["updated_at"] = self.clock.now()
        for tid, trip in self._state["trips"].items():
            if trip["status"] == T_SCHEDULED:
                trip["planned_load"] = list(sol["trip_loads"].get(tid, []))

    def _reprotect_locked(self, reason: str) -> Dict[str, Any]:
        """Greedy acceptance-order protection after a condition change.

        Walk ACTIVE orders in acceptance (seq) order and keep an order iff a
        feasible arrangement exists for the already-kept prefix plus it.
        """
        active = [o for o in self._state["orders"].values() if o["status"] == O_ACTIVE]
        active.sort(key=lambda o: (int(o["seq"]), o["order_id"]))
        kept: List[Dict[str, Any]] = []
        last_sol: Optional[Dict[str, Any]] = None
        unfulfillable: List[Dict[str, Any]] = []
        now_slot = int(self._state["current_slot"])
        for order in active:
            sol = solve_arrangement(kept + [order], self._state["items"],
                                    self._state["trips"], now_slot)
            if sol["ok"]:
                kept.append(order)
                last_sol = sol
                continue
            order["status"] = O_UNFULFILLABLE
            order["unfulfillable_reason"] = reason
            order["unfulfillable_at_slot"] = now_slot
            order["notice"] = {
                "kind": "UNFULFILLABLE",
                "reason": reason,
                "message": "运输条件变化后无法与更早接单的预约共同兑现，本单标记无法兑现",
                "at_slot": now_slot, "at": self.clock.now(),
            }
            order["assigned_item_id"] = None
            order["route"] = []
            order["updated_at"] = self.clock.now()
            unfulfillable.append({
                "order_id": order["order_id"], "seq": int(order["seq"]),
                "tag": order["tag"], "category": order["category"],
                "locker_id": order["locker_id"], "slot": int(order["slot"]),
                "reason": reason,
            })
            self._record_event("ORDER_UNFULFILLABLE", order_id=order["order_id"],
                               seq=int(order["seq"]), tag=order["tag"],
                               category=order["category"], locker_id=order["locker_id"],
                               slot=int(order["slot"]), reason=reason, at_slot=now_slot)
        if last_sol is not None:
            self._apply_arrangement_locked(
                last_sol, [o["order_id"] for o in kept])
        else:
            for trip in self._state["trips"].values():
                if trip["status"] == T_SCHEDULED:
                    trip["planned_load"] = []
        self._persist()
        self._record_event(
            "REPLAN_PROTECTION", reason=reason, at_slot=now_slot,
            kept_order_ids=[o["order_id"] for o in kept],
            unfulfillable=unfulfillable,
        )
        return {
            "reason": reason,
            "kept_order_ids": [o["order_id"] for o in kept],
            "unfulfillable": unfulfillable,
        }

    def _reapply_survivors_locked(self) -> bool:
        """Recompute and apply an arrangement for all ACTIVE orders.

        Used after plain order expiry.  Returns whether a feasible arrangement
        exists; when it does not (e.g. a shipment currently overdue with no new
        ETA) the previous committed arrangement is left in place and the next
        explicit trip change runs the greedy protection.
        """
        active = [o for o in self._state["orders"].values() if o["status"] == O_ACTIVE]
        sol = solve_arrangement(active, self._state["items"], self._state["trips"],
                                int(self._state["current_slot"]))
        if not sol["ok"]:
            return False
        self._apply_arrangement_locked(sol, [o["order_id"] for o in active])
        self._persist()
        return True

    # ------------------------------------------------------------ reservations
    def create_reservation(self, credential: Dict[str, Any], locker_id: str,
                           category: str, slot: int,
                           request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {
            "credential": credential, "locker_id": locker_id,
            "category": category, "slot": slot,
        }
        return self._idem_run(
            request_id, "create_reservation", content,
            lambda: self._create_locked(credential, locker_id, category, slot),
        )

    def _create_locked(self, credential: Any, locker_id: Any,
                       category: Any, slot: Any) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, True)
            if err is not None:
                return err
            assert cred is not None
            tag = cred["tag"]

            if self.verifier is not None and self.verifier.is_revoked(tag):
                return {"ok": False, "reason": p.REVOKED, "tag": tag}
            if locker_id not in p.LOCKER_IDS:
                return {"ok": False, "reason": p.UNKNOWN_LOCKER,
                        "locker_id": locker_id}
            if not isinstance(category, str) or not category.strip():
                return {"ok": False, "reason": p.BAD_REQUEST,
                        "detail": "category must be a non-empty string"}
            category = category.strip()
            known_categories = sorted({
                i["category"] for i in self._state["items"].values()
                if i.get("category")
            })
            if category not in known_categories:
                return {"ok": False, "reason": RESERVATION_UNKNOWN_CATEGORY,
                        "category": category, "known_categories": known_categories}
            if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
                return {"ok": False, "reason": BAD_SLOT}
            now_slot = int(self._state["current_slot"])
            if slot <= now_slot:
                return {"ok": False, "reason": SLOT_NOT_FUTURE,
                        "slot": slot, "current_slot": now_slot,
                        "detail": "pickup slot must not have started yet"}

            old_id = self._state["tag_order"].get(tag)
            old = self._state["orders"].get(old_id) if old_id else None
            if old is not None and old["status"] == O_ACTIVE:
                return {"ok": False, "reason": ORDER_EXISTS,
                        "order_id": old["order_id"], "status": old["status"]}
            if old is not None and old["status"] == O_FULFILLED:
                return {"ok": False, "reason": CREDENTIAL_ALREADY_USED,
                        "order_id": old["order_id"]}

            self._state["seq"] += 1
            seq = int(self._state["seq"])
            order_id = p.new_id("rsv-")
            order = {
                "order_id": order_id,
                "seq": seq,
                "week": int(cred["week"]),
                "tag": tag,
                "cred_id": cred.get("cred_id"),
                "locker_id": locker_id,
                "category": category,
                "slot": int(slot),
                "status": O_ACTIVE,
                "assigned_item_id": None,
                "route": [],
                "notice": None,
                "pickup": None,
                "created_at": self.clock.now(),
                "updated_at": self.clock.now(),
                "cancelled_at": None,
                "expired_at_slot": None,
                "unfulfillable_reason": None,
                "fulfilled_at": None,
                "borrow_event_id": None,
                "claim_id": None,
            }

            active = [o for o in self._state["orders"].values() if o["status"] == O_ACTIVE]
            sol = solve_arrangement(active + [order], self._state["items"],
                                    self._state["trips"], now_slot)
            if not sol["ok"]:
                # No arrangement for old + new: reject WITHOUT creating the
                # order or touching the existing arrangement.
                self._state["seq"] -= 1
                return {
                    "ok": False,
                    "reason": ORDER_PLAN_INFEASIBLE,
                    "category": category, "locker_id": locker_id, "slot": slot,
                    "active_order_count": len(active),
                    "detail": "no feasible stock preparation for all valid orders",
                }

            self._state["orders"][order_id] = order
            self._state["tag_order"][tag] = order_id
            self._apply_arrangement_locked(sol, [o["order_id"] for o in active] + [order_id])
            self._persist()
            self._record_event(
                "ORDER_BOOKED", order_id=order_id, seq=seq, tag=tag,
                week=int(cred["week"]), locker_id=locker_id, category=category,
                slot=int(slot),
                assigned_item_id=order["assigned_item_id"],
                route=order["route"],
                trip_loads=sol["trip_loads"],
            )
            return {
                "ok": True,
                "order": self._student_order_view(order),
                "preparation": {
                    "assigned_item_id": order["assigned_item_id"],
                    "route": copy.deepcopy(order["route"]),
                    "trip_loads": copy.deepcopy(sol["trip_loads"]),
                },
            }

    def cancel_reservation(self, credential: Dict[str, Any],
                           order_id: Optional[str] = None,
                           request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"credential": credential, "order_id": order_id}
        return self._idem_run(
            request_id, "cancel_reservation", content,
            lambda: self._cancel_locked(credential, order_id),
        )

    def _cancel_locked(self, credential: Any, order_id: Optional[str]) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, False)
            if err is not None:
                return err
            assert cred is not None
            tag = cred["tag"]
            order = self._find_owned_order_locked(tag, order_id)
            if isinstance(order, dict) and order.get("ok") is False:
                return order
            assert order is not None
            if order["status"] != O_ACTIVE:
                return {"ok": False, "reason": ORDER_NOT_ACTIVE,
                        "order_id": order["order_id"], "status": order["status"]}
            order["status"] = O_CANCELLED
            order["cancel_reason"] = "student_cancel"
            order["cancelled_at"] = self.clock.now()
            order["notice"] = {
                "kind": "CANCELLED", "message": "预约人主动取消",
                "at_slot": int(self._state["current_slot"]), "at": self.clock.now(),
            }
            order["assigned_item_id"] = None
            order["route"] = []
            order["updated_at"] = self.clock.now()
            self._persist()
            self._record_event("ORDER_CANCELLED", order_id=order["order_id"], tag=tag,
                               seq=int(order["seq"]), reason="student_cancel")
            replan = self._reprotect_locked("student_cancel")
            return {"ok": True, "order_id": order["order_id"],
                    "status": O_CANCELLED, "replan": replan}

    def on_credential_revoked(self, tags: List[str],
                              reason: str = "credential_cancelled") -> Dict[str, Any]:
        """Release every live reservation belonging to revoked weekly tags.

        Wired to the Issuer cancellation path (the credential itself is then
        rejected by the Verifier).  Already-shipped transport keeps running;
        only the reservation demand and its replannable arrangements release.
        """
        with self._lock:
            released: List[str] = []
            for tag in sorted(set(tags or [])):
                oid = self._state["tag_order"].get(tag)
                order = self._state["orders"].get(oid) if oid else None
                if order is not None and order["status"] == O_ACTIVE:
                    order["status"] = O_CANCELLED
                    order["cancel_reason"] = reason
                    order["cancelled_at"] = self.clock.now()
                    order["notice"] = {
                        "kind": "CANCELLED", "reason": reason,
                        "message": "周凭据已取消，预约同步释放",
                        "at_slot": int(self._state["current_slot"]),
                        "at": self.clock.now(),
                    }
                    order["assigned_item_id"] = None
                    order["route"] = []
                    order["updated_at"] = self.clock.now()
                    released.append(order["order_id"])
                    self._record_event("ORDER_CANCELLED", order_id=order["order_id"],
                                       tag=tag, seq=int(order["seq"]), reason=reason)
            replan = None
            if released:
                replan = self._reprotect_locked(reason)
            else:
                self._persist()
            return {"ok": True, "released_order_ids": released, "replan": replan}

    def _find_owned_order_locked(self, tag: str,
                                  order_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if order_id is not None:
            order = self._state["orders"].get(order_id)
            if order is None:
                return {"ok": False, "reason": UNKNOWN_ORDER, "order_id": order_id}
            if order.get("tag") != tag:
                return {"ok": False, "reason": NOT_ORDER_OWNER, "order_id": order_id}
            return order
        oid = self._state["tag_order"].get(tag)
        order = self._state["orders"].get(oid) if oid else None
        if order is None:
            return {"ok": False, "reason": UNKNOWN_ORDER,
                    "detail": "no reservation for this credential"}
        return order

    # ------------------------------------------------------------- trip ops
    def depart_trip(self, trip_id: str,
                    request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"trip_id": trip_id}
        return self._idem_run(
            request_id, "depart_trip", content,
            lambda: self._depart_locked(trip_id),
        )

    def _depart_locked(self, trip_id: str) -> Dict[str, Any]:
        with self._lock:
            trip = self._state["trips"].get(trip_id)
            if trip is None:
                return {"ok": False, "reason": UNKNOWN_TRIP, "trip_id": trip_id}
            if trip["status"] == T_DEPARTED:
                return {"ok": False, "reason": TRIP_ALREADY_DEPARTED,
                        "trip_id": trip_id, "manifest": trip.get("manifest")}
            if trip["status"] == T_RECEIVED:
                return {"ok": False, "reason": TRIP_ALREADY_RECEIVED, "trip_id": trip_id}
            if trip["status"] in (T_CANCELLED, T_MISSED):
                return {"ok": False, "reason": TRIP_NOT_SCHEDULED,
                        "trip_id": trip_id, "status": trip["status"]}
            now_slot = int(self._state["current_slot"])
            if now_slot > int(trip["depart_slot"]):
                trip["status"] = T_MISSED
                trip["cancel_reason"] = "departure_slot_passed"
                trip["missed_at_slot"] = now_slot
                self._persist()
                self._record_event("TRIP_MISSED", trip_id=trip_id,
                                   depart_slot=trip["depart_slot"], at_slot=now_slot)
                self._reprotect_locked("trip_missed")
                return {"ok": False, "reason": TRIP_DEPARTURE_WINDOW_PASSED,
                        "trip_id": trip_id, "current_slot": now_slot,
                        "depart_slot": trip["depart_slot"]}

            manifest = list(trip.get("planned_load") or [])
            invalid: List[Dict[str, Any]] = []
            for iid in manifest:
                item = self._state["items"].get(iid)
                if item is None or item.get("state") != I_STOCK \
                        or item.get("location") != trip["origin"]:
                    invalid.append({"item_id": iid,
                                    "state": item.get("state") if item else None,
                                    "location": item.get("location") if item else None})
            if invalid:
                return {"ok": False, "reason": TRIP_LOAD_INVALID,
                        "trip_id": trip_id, "invalid": invalid}
            if len(manifest) > int(trip["capacity"]):
                return {"ok": False, "reason": TRIP_CAPACITY_EXCEEDED,
                        "trip_id": trip_id, "load_count": len(manifest),
                        "capacity": int(trip["capacity"])}

            # The whole confirmed loading list becomes the fixed manifest:
            # physical items leave the origin cabinet from this instant.
            trip["status"] = T_DEPARTED
            trip["manifest"] = list(manifest)
            trip["departed_at_slot"] = now_slot
            trip["departed_at"] = self.clock.now()
            for iid in manifest:
                item = self._state["items"][iid]
                item["state"] = I_TRANSIT
                item["trip_id"] = trip_id
                item["location"] = None
                item["hold"] = None
                item["held_tag"] = None
            self._persist()
            self._record_event("TRIP_DEPARTED", trip_id=trip_id,
                                origin=trip["origin"], destination=trip["destination"],
                                manifest=manifest, load_count=len(manifest),
                                capacity=int(trip["capacity"]), at_slot=now_slot)
            return {
                "ok": True, "trip_id": trip_id, "status": T_DEPARTED,
                "manifest": list(manifest), "load_count": len(manifest),
                "capacity": int(trip["capacity"]),
                "departed_at_slot": now_slot,
                "board": self._trip_view(trip),
            }

    def receive_trip(self, trip_id: str,
                     received_item_ids: Optional[List[str]] = None,
                     request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"trip_id": trip_id, "received_item_ids": received_item_ids}
        return self._idem_run(
            request_id, "receive_trip", content,
            lambda: self._receive_locked(trip_id, received_item_ids),
        )

    def _receive_locked(self, trip_id: str,
                        received_item_ids: Optional[List[str]]) -> Dict[str, Any]:
        with self._lock:
            trip = self._state["trips"].get(trip_id)
            if trip is None:
                return {"ok": False, "reason": UNKNOWN_TRIP, "trip_id": trip_id}
            if trip["status"] == T_RECEIVED:
                return {"ok": False, "reason": TRIP_ALREADY_RECEIVED,
                        "trip_id": trip_id,
                        "actual_received": trip.get("actual_received")}
            if trip["status"] != T_DEPARTED:
                return {"ok": False, "reason": TRIP_NOT_DEPARTED,
                        "trip_id": trip_id, "status": trip["status"]}
            manifest = list(trip.get("manifest") or [])
            if received_item_ids is None:
                actual = list(manifest)
            else:
                if not isinstance(received_item_ids, list):
                    return {"ok": False, "reason": p.BAD_REQUEST,
                            "detail": "received_item_ids must be a list"}
                actual = [str(x) for x in received_item_ids]
                if sorted(actual) != sorted(manifest):
                    return {"ok": False, "reason": TRIP_RECEIPT_MISMATCH,
                            "trip_id": trip_id, "manifest": manifest,
                            "received": actual}
            now_slot = int(self._state["current_slot"])
            trip["status"] = T_RECEIVED
            trip["actual_received"] = list(actual)
            trip["received_at_slot"] = now_slot
            trip["received_at"] = self.clock.now()
            recall_quarantined: List[str] = []
            for iid in actual:
                item = self._state["items"].get(iid)
                if item is None:
                    # Defensive: a manifest item must exist; register it if not.
                    item = {"instrument_id": iid, "category": None}
                    self._state["items"][iid] = item
                item["trip_id"] = None
                item["hold"] = None
                item["held_tag"] = None
                if item.get("recall_id"):
                    # Departed manifest keeps the physical item and the original
                    # receipt requirement; on actual receipt it goes DIRECTLY to
                    # the destination cabinet's recall-inspection state.
                    item["state"] = I_RECALL_INSPECT
                    item["location"] = trip["destination"]
                    recall_quarantined.append(iid)
                else:
                    item["state"] = I_STOCK
                    item["location"] = trip["destination"]
            self._persist()
            self._record_event("TRIP_RECEIVED", trip_id=trip_id,
                               destination=trip["destination"],
                               actual_received=actual, count=len(actual),
                               recall_quarantined=recall_quarantined,
                               at_slot=now_slot)
            return {
                "ok": True, "trip_id": trip_id, "status": T_RECEIVED,
                "destination": trip["destination"],
                "actual_received": list(actual), "received_count": len(actual),
                "received_at_slot": now_slot,
                "recall_quarantined": recall_quarantined,
                "board": self._trip_view(trip),
            }

    def update_trip_eta(self, trip_id: str, arrive_slot: int,
                        request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"trip_id": trip_id, "arrive_slot": arrive_slot}
        return self._idem_run(
            request_id, "update_trip_eta", content,
            lambda: self._eta_locked(trip_id, arrive_slot, request_id),
        )

    def _eta_locked(self, trip_id: str, arrive_slot: Any,
                    request_id: Optional[str]) -> Dict[str, Any]:
        with self._lock:
            trip = self._state["trips"].get(trip_id)
            if trip is None:
                return {"ok": False, "reason": UNKNOWN_TRIP, "trip_id": trip_id}
            if trip["status"] == T_RECEIVED:
                return {"ok": False, "reason": TRIP_ALREADY_RECEIVED, "trip_id": trip_id}
            if trip["status"] != T_DEPARTED:
                return {"ok": False, "reason": TRIP_NOT_DEPARTED,
                        "trip_id": trip_id, "status": trip["status"]}
            if not isinstance(arrive_slot, int) or isinstance(arrive_slot, bool) \
                    or arrive_slot < 0:
                return {"ok": False, "reason": BAD_SLOT}
            if int(arrive_slot) <= int(trip["arrive_slot"]):
                return {"ok": False, "reason": ETA_NOT_LATER,
                        "trip_id": trip_id,
                        "current_arrive_slot": trip["arrive_slot"],
                        "requested": arrive_slot}
            old = int(trip["arrive_slot"])
            trip["arrive_slot"] = int(arrive_slot)
            trip.setdefault("eta_history", []).append({
                "old_arrive_slot": old,
                "new_arrive_slot": int(arrive_slot),
                "at_slot": int(self._state["current_slot"]),
                "at": self.clock.now(),
                "request_id": request_id,
            })
            self._persist()
            self._record_event("TRIP_ETA_UPDATED", trip_id=trip_id,
                               old_arrive_slot=old, new_arrive_slot=int(arrive_slot),
                               at_slot=int(self._state["current_slot"]))
            replan = self._reprotect_locked("trip_eta_updated")
            return {"ok": True, "trip_id": trip_id,
                    "arrive_slot": int(arrive_slot), "replan": replan,
                    "board": self._trip_view(trip)}

    def cancel_trip(self, trip_id: str,
                    request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"trip_id": trip_id}
        return self._idem_run(
            request_id, "cancel_trip", content,
            lambda: self._cancel_trip_locked(trip_id),
        )

    def _cancel_trip_locked(self, trip_id: str) -> Dict[str, Any]:
        with self._lock:
            trip = self._state["trips"].get(trip_id)
            if trip is None:
                return {"ok": False, "reason": UNKNOWN_TRIP, "trip_id": trip_id}
            if trip["status"] != T_SCHEDULED:
                return {"ok": False, "reason": TRIP_NOT_SCHEDULED,
                        "trip_id": trip_id, "status": trip["status"]}
            now_slot = int(self._state["current_slot"])
            if now_slot > int(trip["depart_slot"]):
                trip["status"] = T_MISSED
                trip["cancel_reason"] = "departure_slot_passed"
                trip["missed_at_slot"] = now_slot
                self._persist()
                self._record_event("TRIP_MISSED", trip_id=trip_id,
                                   depart_slot=trip["depart_slot"], at_slot=now_slot)
                self._reprotect_locked("trip_missed")
                return {"ok": False, "reason": TRIP_DEPARTURE_WINDOW_PASSED,
                        "trip_id": trip_id}
            trip["status"] = T_CANCELLED
            trip["cancel_reason"] = "school_cancelled"
            trip["cancelled_at_slot"] = now_slot
            trip["cancelled_at"] = self.clock.now()
            # Items on the adjustable list never left their origin cabinet;
            # the list is retained on the record but no longer schedules edge.
            self._persist()
            self._record_event("TRIP_CANCELLED", trip_id=trip_id,
                               origin=trip["origin"], destination=trip["destination"],
                               planned_load=list(trip.get("planned_load") or []),
                               at_slot=now_slot)
            replan = self._reprotect_locked("trip_cancelled")
            return {"ok": True, "trip_id": trip_id, "status": T_CANCELLED,
                    "replan": replan, "board": self._trip_view(trip)}

    # ------------------------------------------------------- pickup fulfillment
    def prepare_pickup(self, tag: str, order_id: str,
                       locker_id: str) -> Dict[str, Any]:
        """Linearization check before the Verifier claim / cabinet opening.

        Verifies ownership, slot window and that the assigned physical item is
        already received and in this cabinet's stock; atomically puts the item
        into PICKUP_HELD and the order into a prepared phase.  A failure here
        happens BEFORE the weekly tag is claimed, so the credential is not
        consumed (e.g. goods still in transit).
        """
        with self._lock:
            order = self._state["orders"].get(order_id)
            if order is None:
                return {"ok": False, "reason": UNKNOWN_ORDER, "order_id": order_id}
            if order.get("tag") != tag:
                return {"ok": False, "reason": NOT_ORDER_OWNER, "order_id": order_id}
            if order["status"] == O_FULFILLED:
                return {"ok": False, "reason": ORDER_FULFILLED,
                        "order_id": order_id,
                        "borrow_event_id": order.get("borrow_event_id")}
            if order["status"] == O_EXPIRED:
                return {"ok": False, "reason": ORDER_EXPIRED,
                        "order_id": order_id, "status": O_EXPIRED}
            if order["status"] != O_ACTIVE:
                return {"ok": False, "reason": ORDER_NOT_ACTIVE,
                        "order_id": order_id, "status": order["status"]}
            now_slot = int(self._state["current_slot"])
            if now_slot < int(order["slot"]):
                return {"ok": False, "reason": PICKUP_TOO_EARLY,
                        "order_id": order_id, "current_slot": now_slot,
                        "pickup_slot": int(order["slot"])}
            if now_slot > int(order["slot"]):
                order["status"] = O_EXPIRED
                order["expired_at_slot"] = now_slot
                order["notice"] = {"kind": "EXPIRED",
                                    "message": "超过预约时隙，预约释放",
                                    "at_slot": now_slot, "at": self.clock.now()}
                order["assigned_item_id"] = None
                order["route"] = []
                self._persist()
                self._record_event("ORDER_EXPIRED", order_id=order_id, tag=tag,
                                   slot=int(order["slot"]), at_slot=now_slot)
                self._reapply_survivors_locked()
                return {"ok": False, "reason": ORDER_EXPIRED, "order_id": order_id}

            if order.get("pickup") and order["pickup"].get("phase") == "PREPARED":
                return {"ok": False, "reason": PICKUP_IN_PROGRESS, "order_id": order_id}

            item_id = order.get("assigned_item_id")
            item = self._state["items"].get(item_id) if item_id else None
            if item is None:
                return {"ok": False, "reason": TRIP_LOAD_INVALID,
                        "order_id": order_id, "detail": "order has no assigned item"}
            if item.get("state") == I_TRANSIT:
                trip = self._state["trips"].get(item.get("trip_id"))
                return {
                    "ok": False, "reason": GOODS_NOT_ARRIVED,
                    "order_id": order_id, "item_id": item_id,
                    "trip_id": item.get("trip_id"),
                    "effective_arrive_slot": trip.get("arrive_slot") if trip else None,
                    "current_slot": now_slot,
                }
            if item.get("state") != I_STOCK or item.get("location") != locker_id:
                return {"ok": False, "reason": TRIP_LOAD_INVALID,
                        "order_id": order_id, "item_id": item_id,
                        "detail": "assigned item is not physically in this cabinet",
                        "item_state": item.get("state"),
                        "location": item.get("location"), "required_locker": locker_id}

            item["state"] = I_PICKUP_HELD
            item["hold"] = {"tag": tag, "order_id": order_id,
                            "at_slot": now_slot, "at": self.clock.now()}
            item["held_tag"] = tag
            order["pickup"] = {"phase": "PREPARED", "at_slot": now_slot,
                               "at": self.clock.now(), "item_id": item_id}
            order["updated_at"] = self.clock.now()
            self._persist()
            self._record_event("PICKUP_PREPARED", order_id=order_id, tag=tag,
                               item_id=item_id, locker_id=locker_id, at_slot=now_slot)
            return {
                "ok": True, "order_id": order_id, "item_id": item_id,
                "category": item.get("category"), "locker_id": locker_id,
                "slot": int(order["slot"]),
            }

    def complete_pickup(self, order_id: str, tag: str, item_id: str,
                        borrow_event_id: str, claim_id: Optional[str] = None) -> Dict[str, Any]:
        """Mark the reserved order fulfilled and the item out to the student.

        Idempotent: a retry after a lost response/crash with the same durable
        BORROW event returns the already-completed fact.
        """
        with self._lock:
            order = self._state["orders"].get(order_id)
            if order is None:
                return {"ok": False, "reason": UNKNOWN_ORDER, "order_id": order_id}
            if order.get("tag") != tag:
                return {"ok": False, "reason": NOT_ORDER_OWNER, "order_id": order_id}
            if order["status"] == O_FULFILLED:
                return {"ok": True, "already": True, "order_id": order_id,
                        "status": O_FULFILLED,
                        "borrow_event_id": order.get("borrow_event_id"),
                        "item_id": order.get("assigned_item_id") or item_id}
            item = self._state["items"].get(item_id)
            if item is not None:
                item["state"] = I_OUT
                item["location"] = None
                item["trip_id"] = None
                item["held_tag"] = tag
                item["hold"] = None
            order["status"] = O_FULFILLED
            order["assigned_item_id"] = item_id
            order["fulfilled_at"] = self.clock.now()
            order["fulfilled_at_slot"] = int(self._state["current_slot"])
            order["borrow_event_id"] = borrow_event_id
            order["claim_id"] = claim_id
            order["pickup"] = {"phase": "DONE", "at": self.clock.now(),
                                "borrow_event_id": borrow_event_id}
            order["updated_at"] = self.clock.now()
            self._persist()
            self._record_event("ORDER_FULFILLED", order_id=order_id, tag=tag,
                               item_id=item_id, borrow_event_id=borrow_event_id,
                               claim_id=claim_id, at_slot=int(self._state["current_slot"]))
            return {"ok": True, "order_id": order_id, "status": O_FULFILLED,
                    "item_id": item_id, "borrow_event_id": borrow_event_id}

    def abort_pickup(self, order_id: str, tag: str, reason: Optional[str] = None) -> Dict[str, Any]:
        """Release a prepared pickup after the Verifier claim failed."""
        with self._lock:
            order = self._state["orders"].get(order_id)
            if order is None or order.get("tag") != tag:
                return {"ok": False, "reason": NOT_ORDER_OWNER}
            pickup = order.get("pickup") or {}
            item_id = pickup.get("item_id") or order.get("assigned_item_id")
            item = self._state["items"].get(item_id) if item_id else None
            if item is not None and item.get("state") == I_PICKUP_HELD:
                item["state"] = I_STOCK
                item["location"] = order["locker_id"]
                item["hold"] = None
                item["held_tag"] = None
            if pickup.get("phase") == "PREPARED":
                order["pickup"] = None
            self._persist()
            self._record_event("PICKUP_ABORTED", order_id=order_id, tag=tag,
                               item_id=item_id, reason=reason)
            return {"ok": True, "order_id": order_id, "released_item_id": item_id}

    # ------------------------------------------------------------ walk-in gate
    def authorize_walkin(self, tag: str, locker_id: str,
                        category: Optional[str] = None) -> Dict[str, Any]:
        """Choose an in-stock item for a pilot-cabinet walk-in borrow.

        The gate removes the candidate item from resources and requires a
        feasible arrangement for every CURRENT ACTIVE reservation; the
        first deterministic candidate that preserves all reservations is
        atomically held for this credential.  A credential with a live
        reservation is told to cancel it first (the prescribed path is
        cancel-then-walk-in).
        """
        with self._lock:
            if locker_id not in p.LOCKER_IDS:
                return {"ok": False, "reason": p.UNKNOWN_LOCKER, "locker_id": locker_id}
            oid = self._state["tag_order"].get(tag)
            own = self._state["orders"].get(oid) if oid else None
            if own is not None and own["status"] == O_ACTIVE:
                return {"ok": False, "reason": ORDER_ALREADY_ACTIVE,
                        "order_id": own["order_id"],
                        "hint": "cancel the reservation before walk-in borrowing"}
            if category is not None:
                if not isinstance(category, str) or not category.strip():
                    return {"ok": False, "reason": p.BAD_REQUEST}
                category = category.strip()

            candidates = sorted(
                (iid for iid, it in self._state["items"].items()
                 if it.get("state") == I_STOCK and it.get("location") == locker_id
                 and (category is None or it.get("category") == category)),
            )
            if not candidates:
                return {"ok": False, "reason": p.NO_AVAILABLE_INSTRUMENT,
                        "locker_id": locker_id, "category": category}

            active = [o for o in self._state["orders"].values() if o["status"] == O_ACTIVE]
            now_slot = int(self._state["current_slot"])
            for candidate in candidates:
                # Hypothetical world after this physical item leaves.
                trial_items = copy.deepcopy(self._state["items"])
                trial_items[candidate]["state"] = I_OUT
                trial_items[candidate]["location"] = None
                sol = solve_arrangement(active, trial_items, self._state["trips"], now_slot)
                if not sol["ok"]:
                    continue
                # Commit the reservation arrangement that survives the removal.
                self._apply_arrangement_locked(sol, [o["order_id"] for o in active])
                item = self._state["items"][candidate]
                item["state"] = I_WALKIN_HELD
                item["hold"] = {"tag": tag, "at_slot": now_slot, "at": self.clock.now(),
                                "via": "walkin"}
                item["held_tag"] = tag
                self._persist()
                self._record_event("WALKIN_AUTHORIZED", tag=tag, locker_id=locker_id,
                                   item_id=candidate, category=item.get("category"),
                                   category_filter=category,
                                   active_orders_preserved=[o["order_id"] for o in active])
                return {"ok": True, "item_id": candidate,
                        "category": item.get("category"), "locker_id": locker_id,
                        "preserved_orders": [o["order_id"] for o in active]}
            return {"ok": False, "reason": WALKIN_RESERVATION_CONFLICT,
                    "locker_id": locker_id, "category": category,
                    "candidates": candidates,
                    "detail": "taking any in-stock item would break an active reservation"}

    def complete_walkin(self, item_id: str, tag: str, borrow_event_id: str,
                        claim_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            item = self._state["items"].get(item_id)
            if item is None:
                return {"ok": False, "reason": p.UNKNOWN_ITEM, "item_id": item_id}
            if item.get("state") == I_OUT and item.get("held_tag") == tag:
                return {"ok": True, "already": True, "item_id": item_id}
            item["state"] = I_OUT
            item["location"] = None
            item["trip_id"] = None
            item["held_tag"] = tag
            item["hold"] = None
            self._persist()
            self._record_event("WALKIN_COMPLETED", tag=tag, item_id=item_id,
                               borrow_event_id=borrow_event_id, claim_id=claim_id)
            return {"ok": True, "item_id": item_id, "status": I_OUT}

    def release_walkin_hold(self, item_id: str, tag: str,
                            reason: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            item = self._state["items"].get(item_id)
            if item is not None and item.get("state") == I_WALKIN_HELD \
                    and item.get("held_tag") == tag:
                item["state"] = I_STOCK
                item["location"] = (item.get("hold") or {}).get("locker_id") or item.get("location")
                # location was preserved on the record while held.
                if not item.get("location"):
                    item["location"] = self._state["enabled_lockers"][0] if self._state["enabled_lockers"] else p.LOCKER_A
                item["hold"] = None
                item["held_tag"] = None
                self._persist()
                self._record_event("WALKIN_HOLD_RELEASED", item_id=item_id, tag=tag,
                                   reason=reason)
            return {"ok": True, "item_id": item_id}

    # ------------------------------------------------------------- returns
    def accept_returned_item(self, instrument_id: str, locker_id: str,
                             tag: Optional[str] = None,
                             return_event_id: Optional[str] = None) -> Dict[str, Any]:
        """Put the actually returned physical item into the receiving cabinet.

        Works for registered items and for ids first seen via a return (e.g.
        an item received through an exchange swap); the school can upgrade a
        missing category later via ``register_inventory``.
        """
        with self._lock:
            if not isinstance(instrument_id, str) or not instrument_id.strip():
                return {"ok": False, "reason": p.MISSING_ITEM_ID}
            iid = instrument_id.strip()
            if locker_id not in p.LOCKER_IDS:
                return {"ok": False, "reason": p.UNKNOWN_LOCKER, "locker_id": locker_id}
            item = self._state["items"].get(iid)
            added = False
            if item is None:
                item = {
                    "instrument_id": iid, "category": None,
                    "state": I_STOCK, "location": locker_id, "trip_id": None,
                    "held_tag": None, "hold": None,
                    "registered_at": self.clock.now(),
                    "registered_slot": int(self._state["current_slot"]),
                    "registered_via": "return",
                    "last_return_event_id": None,
                }
                self._state["items"][iid] = item
                added = True
            if return_event_id and item.get("last_return_event_id") == return_event_id:
                return {"ok": True, "dedup": True, "item_id": iid,
                        "location": locker_id, "category": item.get("category"),
                        "recall_id": item.get("recall_id"),
                        "recall_quarantined": item.get("state") == I_RECALL_INSPECT}
            recall_id = item.get("recall_id")
            item["trip_id"] = None
            item["hold"] = None
            item["held_tag"] = None
            item["last_return_event_id"] = return_event_id
            item["last_return_at"] = self.clock.now()
            if recall_id:
                # A recalled item coming back through the original return flow
                # settles the borrowing (the locker signs the normal receipt)
                # but the physical item goes straight to 待检 at this cabinet.
                item["state"] = I_RECALL_INSPECT
                item["location"] = locker_id
            else:
                item["state"] = I_STOCK
                item["location"] = locker_id
            self._persist()
            self._record_event("ITEM_RETURNED", item_id=iid, locker_id=locker_id,
                               tag=tag, return_event_id=return_event_id, added=added,
                               category=item.get("category"),
                               recall_id=recall_id,
                               recall_quarantined=bool(recall_id))
            return {"ok": True, "item_id": iid, "location": locker_id,
                    "category": item.get("category"), "added": added,
                    "recall_id": recall_id,
                    "recall_quarantined": bool(recall_id)}

    # ------------------------------------------------------------- recall hooks
    def apply_recall_registration(self, item_id: str, recall_id: str,
                                  reason: str) -> Dict[str, Any]:
        """Apply a recall to the stock/transport ledger atomically.

        * stamps the item with the open recall id (planner/walk-in filters use
          the marker);
        * removes the item from every SCHEDULED (un-departed) trip's planned
          load; departed manifests are untouched (fixed receipt requirements);
        * an in-cabinet (IN_STOCK) item is taken into RECALL_INSPECT at once;
        * runs the existing acceptance-order protection replan so affected
          reservations are adjusted by the same rules as trip cancellation.
        """
        with self._lock:
            item = self._state["items"].get(item_id)
            item_state = item.get("state") if item else None
            location = item.get("location") if item else None
            removed_from_trips: List[str] = []
            for trip in self._state["trips"].values():
                if trip.get("status") == T_SCHEDULED and item_id in \
                        (trip.get("planned_load") or []):
                    trip["planned_load"] = [
                        x for x in trip["planned_load"] if x != item_id
                    ]
                    removed_from_trips.append(trip["trip_id"])

            if item is not None:
                item["recall_id"] = recall_id
                item["recall_reason"] = reason
                item["recalled_at"] = self.clock.now()
                if item.get("state") == I_STOCK and item.get("location") in p.LOCKER_IDS:
                    item["state"] = I_RECALL_INSPECT
                    item_state = I_RECALL_INSPECT
                    location = item["location"]
                self._persist()

            replan = self._reprotect_locked("recall_item_recalled")
            self._record_event(
                "RECALL_APPLIED", recall_id=recall_id, item_id=item_id,
                reason=reason, item_state=item_state, location=location,
                removed_from_trips=removed_from_trips,
                kept_order_ids=replan.get("kept_order_ids"),
                unfulfillable=[u["order_id"] for u in replan.get("unfulfillable", [])],
            )
            return {"ok": True, "item_id": item_id, "item_state": item_state,
                    "location": location,
                    "removed_from_trips": removed_from_trips, "replan": replan}

    def complete_recall_repair(self, item_id: str, recall_id: str,
                               locker_id: Optional[str] = None) -> Dict[str, Any]:
        """Restore a recalled item to available stock after repair.

        The caller (RecallService.complete_repair) has already enforced the
        takeover gate; this is the atomic ledger transition and refuses to
        clear a marker that belongs to another/later recall or an item that
        is not actually in recall inspection.
        """
        with self._lock:
            item = self._state["items"].get(item_id)
            if item is None:
                return {"ok": False, "reason": p.UNKNOWN_ITEM, "item_id": item_id}
            if item.get("recall_id") != recall_id:
                return {"ok": False, "reason": p.RECALL_NOT_TAKEN_OVER,
                        "item_id": item_id,
                        "current_recall_id": item.get("recall_id")}
            if item.get("state") != I_RECALL_INSPECT \
                    or item.get("location") not in p.LOCKER_IDS:
                return {"ok": False, "reason": p.RECALL_NOT_TAKEN_OVER,
                        "item_id": item_id, "state": item.get("state"),
                        "location": item.get("location")}
            restored_locker = item["location"]
            if locker_id is not None and locker_id != restored_locker:
                return {"ok": False, "reason": p.RECALL_BAD_LOCKER,
                        "item_id": item_id, "inspect_locker": restored_locker,
                        "requested_locker": locker_id}
            item["state"] = I_STOCK
            item["location"] = restored_locker
            item["trip_id"] = None
            item["hold"] = None
            item["held_tag"] = None
            item["recall_id"] = None
            item.pop("recall_reason", None)
            item["repaired_at"] = self.clock.now()
            self._persist()
            self._record_event("RECALL_REPAIRED", recall_id=recall_id,
                               item_id=item_id, restored_locker=restored_locker)
            return {"ok": True, "item_id": item_id,
                    "state": I_STOCK, "restored_locker": restored_locker}

    def recall_replace_commit(self, category: str, locker_id: str, tag: str,
                             recall_id: str, old_item_id: str) -> Dict[str, Any]:
        """Atomic recall replacement hand-over at one cabinet.

        Selects the lexicographically smallest same-category item that is
        really IN_STOCK at ``locker_id`` and whose removal still permits a
        feasible arrangement for every ACTIVE reservation (same preservation
        rule as the walk-in gate).  On success the replacement item is committed
        OUT to ``tag`` (no Verifier claim: the original weekly tag was already
        claimed by the original borrowing and replacement adds no
        qualification) and the faulty ``old_item_id`` is quarantined at this
        cabinet.  On failure no state changes.
        """
        with self._lock:
            if locker_id not in p.LOCKER_IDS:
                return {"ok": False, "reason": p.UNKNOWN_LOCKER, "locker_id": locker_id}
            if not isinstance(category, str) or not category.strip():
                return {"ok": False, "reason": p.RECALL_ITEM_UNCATEGORIZED}
            category = category.strip()

            old = self._state["items"].get(old_item_id)
            if old is None or old.get("recall_id") != recall_id:
                return {"ok": False, "reason": p.RECALL_ITEM_NOT_RECALLED,
                        "item_id": old_item_id, "recall_id": recall_id}

            candidates = sorted(
                (iid for iid, it in self._state["items"].items()
                 if it.get("state") == I_STOCK
                 and it.get("location") == locker_id
                 and it.get("category") == category
                 and not it.get("recall_id")
                 and iid != old_item_id),
            )
            if not candidates:
                return {"ok": False, "reason": p.RECALL_REPLACEMENT_UNAVAILABLE,
                        "locker_id": locker_id, "category": category,
                        "candidates": [],
                        "detail": "该柜没有同品类、实有且可用的替换实物；借用与实物状态维持原样"}

            active = [o for o in self._state["orders"].values()
                      if o["status"] == O_ACTIVE]
            now_slot = int(self._state["current_slot"])
            chosen: Optional[str] = None
            chosen_sol: Optional[Dict[str, Any]] = None
            for candidate in candidates:
                trial_items = copy.deepcopy(self._state["items"])
                trial_items[candidate]["state"] = I_OUT
                trial_items[candidate]["location"] = None
                sol = solve_arrangement(active, trial_items,
                                        self._state["trips"], now_slot)
                if sol["ok"]:
                    chosen = candidate
                    chosen_sol = sol
                    break
            if chosen is None or chosen_sol is None:
                return {"ok": False, "reason": p.RECALL_REPLACEMENT_CONFLICT,
                        "locker_id": locker_id, "category": category,
                        "candidates": candidates,
                        "detail": "取走任一合格件都会使某项有效预约无法兑现；状态维持原样"}

            # Commit the surviving reservation arrangement after removal.
            self._apply_arrangement_locked(
                chosen_sol, [o["order_id"] for o in active])

            new_item = self._state["items"][chosen]
            new_item["state"] = I_OUT
            new_item["location"] = None
            new_item["trip_id"] = None
            new_item["held_tag"] = tag
            new_item["hold"] = {
                "tag": tag, "via": "recall_replacement",
                "recall_id": recall_id, "at_slot": now_slot,
                "at": self.clock.now(), "locker_id": locker_id,
            }

            # The faulty item is physically handed back at THIS cabinet and
            # enters recall inspection immediately.
            old["state"] = I_RECALL_INSPECT
            old["location"] = locker_id
            old["trip_id"] = None
            old["hold"] = None
            old["held_tag"] = None

            self._persist()
            self._record_event(
                "RECALL_REPLACEMENT_PICKED", recall_id=recall_id, tag=tag,
                locker_id=locker_id, old_item_id=old_item_id,
                new_item_id=chosen, category=category,
                candidates=candidates,
                preserved_orders=[o["order_id"] for o in active],
                at_slot=now_slot,
            )
            return {
                "ok": True, "item_id": chosen,
                "category": new_item.get("category"),
                "locker_id": locker_id,
                "candidates": candidates,
                "preserved_orders": [o["order_id"] for o in active],
            }

    # ------------------------------------------------------------- week roll
    def rollover_week(self, request_id: Optional[str] = None,
                      week: Optional[int] = None) -> Dict[str, Any]:
        content = {"week": week}
        return self._idem_run(
            request_id, "rollover_week", content,
            lambda: self._rollover_locked(week),
        )

    def _rollover_locked(self, week: Any) -> Dict[str, Any]:
        with self._lock:
            new_week = int(week) if week is not None else int(self.clock.week)
            expired_orders: List[str] = []
            for order in self._state["orders"].values():
                if int(order.get("week", new_week)) < new_week \
                        and order["status"] == O_ACTIVE:
                    order["status"] = O_EXPIRED
                    order["notice"] = {"kind": "WEEK_END", "message": "本周结束，预约失效",
                                       "at": self.clock.now()}
                    order["assigned_item_id"] = None
                    order["route"] = []
                    expired_orders.append(order["order_id"])
            cancelled_trips: List[str] = []
            for trip in self._state["trips"].values():
                if int(trip.get("week", new_week)) < new_week \
                        and trip["status"] == T_SCHEDULED:
                    trip["status"] = T_CANCELLED
                    trip["cancel_reason"] = "week_end"
                    cancelled_trips.append(trip["trip_id"])
            self._state["week"] = new_week
            self._state["current_slot"] = 0
            replan = self._reprotect_locked("week_end") if expired_orders or cancelled_trips else None
            self._persist()
            self._record_event("RESERVATION_WEEK_ROLLOVER", week=new_week,
                               expired_orders=expired_orders,
                               cancelled_trips=cancelled_trips, replan=replan)
            return {"ok": True, "week": new_week,
                    "expired_orders": expired_orders,
                    "cancelled_trips": cancelled_trips, "replan": replan}

    # ------------------------------------------------------------- restart reconcile
    def reconcile_with_lockers(self, lockers: List[Any]) -> Dict[str, Any]:
        """Converge reservation facts with durable cabinet WAL facts.

        Used after a service/cabinet restart: a prepared order whose BORROW
        event already exists in a locker WAL is completed from that event;
        stale prepared holds with no opening are released; RETURN events put
        their actual items back into the receiving cabinet stock.
        """
        with self._lock:
            recovered_orders: List[str] = []
            released_holds: List[str] = []
            returned_items: List[str] = []
            for locker in lockers:
                for body in locker.wal_bodies():
                    etype = body.get("type")
                    if etype == "BORROW" and body.get("reservation_id"):
                        rid = body["reservation_id"]
                        order = self._state["orders"].get(rid)
                        if order is not None and order["status"] == O_ACTIVE:
                            done = self.complete_pickup(
                                rid, body.get("tag", order["tag"]),
                                body.get("instrument_id"), body["event_id"],
                                body.get("claim_id"),
                            )
                            if done.get("ok"):
                                recovered_orders.append(rid)
                    elif etype == "RETURN":
                        iid = body.get("instrument_id")
                        if isinstance(iid, str):
                            r = self.accept_returned_item(
                                iid, locker.locker_id, tag=body.get("tag"),
                                return_event_id=body.get("event_id"),
                            )
                            if r.get("ok") and r.get("item_id") not in returned_items:
                                returned_items.append(r["item_id"])
            # Release stale PREPARED holds that never produced a BORROW event.
            borrow_rids = {
                b.get("reservation_id")
                for locker in lockers for b in locker.wal_bodies()
                if b.get("type") == "BORROW" and b.get("reservation_id")
            }
            for order in self._state["orders"].values():
                pickup = order.get("pickup") or {}
                if order["status"] == O_ACTIVE and pickup.get("phase") == "PREPARED" \
                        and order["order_id"] not in borrow_rids:
                    item_id = pickup.get("item_id") or order.get("assigned_item_id")
                    item = self._state["items"].get(item_id) if item_id else None
                    if item is not None and item.get("state") == I_PICKUP_HELD:
                        item["state"] = I_STOCK
                        item["location"] = order["locker_id"]
                        item["hold"] = None
                        item["held_tag"] = None
                    order["pickup"] = None
                    released_holds.append(order["order_id"])
            self._persist()
            self._record_event("RESERVATION_RECONCILE",
                               recovered_orders=recovered_orders,
                               released_holds=released_holds,
                               returned_items=returned_items)
            return {"ok": True, "recovered_orders": recovered_orders,
                    "released_holds": released_holds,
                    "returned_items": returned_items}

    # ------------------------------------------------------------- views
    def _student_order_view(self, order: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "order_id": order["order_id"],
            "seq": int(order["seq"]),
            "week": int(order["week"]),
            "locker_id": order["locker_id"],
            "category": order["category"],
            "slot": int(order["slot"]),
            "status": order["status"],
            "assigned_item_id": order.get("assigned_item_id"),
            "route": copy.deepcopy(order.get("route") or []),
            "notice": copy.deepcopy(order.get("notice")),
            "created_at": order.get("created_at"),
            "fulfilled_at": order.get("fulfilled_at"),
            "borrow_event_id": order.get("borrow_event_id"),
        }

    def my_view(self, credential: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, False)
            if err is not None:
                return err
            tag = cred["tag"]
            orders = [
                self._student_order_view(o)
                for o in sorted(
                    (o for o in self._state["orders"].values() if o.get("tag") == tag),
                    key=lambda o: (int(o["seq"]), o["order_id"]),
                )
            ]
            return {"ok": True, "orders": orders}

    def get_order(self, credential: Dict[str, Any], order_id: str) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, False)
            if err is not None:
                return err
            order = self._state["orders"].get(order_id)
            if order is None:
                return {"ok": False, "reason": UNKNOWN_ORDER, "order_id": order_id}
            if order.get("tag") != cred["tag"]:
                # Do not reveal whether the id exists for another credential.
                return {"ok": False, "reason": NOT_ORDER_OWNER, "order_id": order_id}
            return {"ok": True, "order": self._student_order_view(order)}

    def _trip_view(self, trip: Dict[str, Any]) -> Dict[str, Any]:
        if trip["status"] == T_SCHEDULED:
            load = list(trip.get("planned_load") or [])
            load_kind = "planned"
        else:
            load = list(trip.get("manifest") or []) if trip.get("manifest") is not None \
                else list(trip.get("planned_load") or [])
            load_kind = "manifest" if trip.get("manifest") is not None else "planned"
        now_slot = int(self._state["current_slot"])
        overdue = (trip["status"] == T_DEPARTED
                   and now_slot > int(trip["arrive_slot"]))
        return {
            "trip_id": trip["trip_id"],
            "seq": int(trip["seq"]),
            "week": int(trip.get("week", self._state.get("week", 1))),
            "origin": trip["origin"],
            "destination": trip["destination"],
            "depart_slot": int(trip["depart_slot"]),
            "arrive_slot": int(trip["arrive_slot"]),
            "capacity": int(trip["capacity"]),
            "status": trip["status"],
            "load_kind": load_kind,
            "current_load": load,
            "load_count": len(load),
            "actual_received": copy.deepcopy(trip.get("actual_received")),
            "overdue": overdue,
            "eta_history": copy.deepcopy(trip.get("eta_history", [])),
            "departed_at_slot": trip.get("departed_at_slot"),
            "received_at_slot": trip.get("received_at_slot"),
            "cancel_reason": trip.get("cancel_reason"),
        }

    def board(self) -> Dict[str, Any]:
        """Teller/school board: current loading lists + receipt situation."""
        with self._lock:
            items = []
            for iid in sorted(self._state["items"].keys()):
                it = self._state["items"][iid]
                items.append({
                    "instrument_id": iid, "category": it.get("category"),
                    "state": it.get("state"), "location": it.get("location"),
                    "trip_id": it.get("trip_id"),
                })
            trips = [self._trip_view(t) for t in
                     sorted(self._state["trips"].values(), key=lambda t: (int(t["seq"]), t["trip_id"]))]
            stock_by_locker: Dict[str, Dict[str, int]] = {
                lid: {} for lid in p.LOCKER_IDS
            }
            for it in self._state["items"].values():
                if it.get("state") == I_STOCK and it.get("location") in p.LOCKER_IDS:
                    bucket = stock_by_locker[it["location"]]
                    bucket[it.get("category") or "<uncategorized>"] = \
                        bucket.get(it.get("category") or "<uncategorized>", 0) + 1
            active_orders = [
                self._student_order_view(o)
                for o in self._state["orders"].values() if o["status"] == O_ACTIVE
            ]
            active_orders.sort(key=lambda o: (o["seq"], o["order_id"]))
            return {
                "ok": True,
                "week": int(self._state["week"]),
                "current_slot": int(self._state["current_slot"]),
                "enabled_lockers": list(self._state["enabled_lockers"]),
                "stock_by_locker": stock_by_locker,
                "inventory": items,
                "trips": trips,
                "active_orders": active_orders,
                "counts": {
                    "items": len(self._state["items"]),
                    "trips": len(self._state["trips"]),
                    "orders": len(self._state["orders"]),
                    "active_orders": len(active_orders),
                },
            }

    def admin_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "week": int(self._state["week"]),
                "current_slot": int(self._state["current_slot"]),
                "seq": int(self._state["seq"]),
                "enabled_lockers": list(self._state["enabled_lockers"]),
                "items": copy.deepcopy(self._state["items"]),
                "trips": copy.deepcopy(self._state["trips"]),
                "orders": copy.deepcopy(self._state["orders"]),
                "tag_order": copy.deepcopy(self._state["tag_order"]),
            }

    # ------------------------------------------------------- unified entry
    def call(self, request: Any) -> Dict[str, Any]:
        """HTTP-isomorphic backend entry: ``{"op": ..., "request_id": ...}``."""
        if not isinstance(request, dict):
            return {"ok": False, "reason": p.BAD_REQUEST}
        op = request.get("op")
        rid = request.get("request_id")
        try:
            if op == "register_inventory":
                return self.register_inventory(request.get("items", []), rid)
            if op == "register_trip":
                return self.register_trip(request.get("trip") or {}, rid)
            if op == "register_trips":
                return self.register_trips(request.get("trips", []), rid)
            if op == "advance_slots":
                return self.advance_slots(int(request.get("slots", 1)), rid)
            if op == "set_current_slot":
                return self.set_current_slot(int(request.get("slot", 0)), rid)
            if op == "create_reservation":
                return self.create_reservation(
                    request.get("credential"), request.get("locker_id"),
                    request.get("category"), request.get("slot"), rid,
                )
            if op == "cancel_reservation":
                return self.cancel_reservation(
                    request.get("credential"), request.get("order_id"), rid,
                )
            if op == "my_view":
                return self.my_view(request.get("credential"))
            if op == "get_order":
                return self.get_order(request.get("credential"), request.get("order_id"))
            if op == "board":
                return self.board()
            if op == "admin_snapshot":
                return self.admin_snapshot()
            if op == "depart_trip":
                return self.depart_trip(request.get("trip_id"), rid)
            if op == "receive_trip":
                return self.receive_trip(
                    request.get("trip_id"), request.get("received_item_ids"), rid)
            if op == "update_trip_eta":
                return self.update_trip_eta(
                    request.get("trip_id"), request.get("arrive_slot"), rid)
            if op == "cancel_trip":
                return self.cancel_trip(request.get("trip_id"), rid)
            if op == "set_library_enabled":
                return self.set_library_enabled(
                    request.get("locker_id"), bool(request.get("enabled", True)))
            if op == "rollover_week":
                return self.rollover_week(rid, request.get("week"))
            return {"ok": False, "reason": RESERVATION_UNKNOWN_OP, "op": op}
        except Exception as exc:  # the entry always returns a result dict
            return {
                "ok": False,
                "reason": RESERVATION_INTERNAL_ERROR,
                "detail": f"{type(exc).__name__}: {exc}",
            }
