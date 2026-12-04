"""End-to-end and invariant tests for the reservation / stock-prepositioning
(预约备货) subsystem added on top of the anonymous borrowing simulation.

Run with:  python3 run_tests.py
or:        python3 -m unittest tests.test_reservation -v
"""

from __future__ import annotations

import itertools
import random
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import inspect_boundary, reservation_source_isolated  # noqa: E402
from anonlocker.codec import open_seal  # noqa: E402
from anonlocker.reservation import (  # noqa: E402
    O_ACTIVE,
    O_CANCELLED,
    O_EXPIRED,
    O_FULFILLED,
    O_UNFULFILLABLE,
    I_TRANSIT,
    I_OUT,
    I_STOCK,
    T_CANCELLED,
    T_DEPARTED,
    T_MISSED,
    T_RECEIVED,
    T_SCHEDULED,
    enumerate_item_routes,
    solve_arrangement,
)
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402


# ---------------------------------------------------------------------------
# Pure planner tests (no world / crypto)
# ---------------------------------------------------------------------------

def item(iid: str, category: str = "violin", state: str = I_STOCK,
         location: Optional[str] = p.LOCKER_A, trip_id: Optional[str] = None) -> dict:
    return {
        "instrument_id": iid, "category": category, "state": state,
        "location": location, "trip_id": trip_id,
    }


def trip(tid: str, origin: str = p.LOCKER_A, dest: str = p.LOCKER_B,
         d: int = 1, a: int = 2, cap: int = 2, status: str = T_SCHEDULED) -> dict:
    return {
        "trip_id": tid, "origin": origin, "destination": dest,
        "depart_slot": d, "arrive_slot": a, "capacity": cap, "status": status,
    }


def order(oid: str, seq: int, locker: str = p.LOCKER_B,
          category: str = "violin", slot: int = 5) -> dict:
    return {"order_id": oid, "seq": seq, "locker_id": locker,
            "category": category, "slot": slot}


class TestPlanner(unittest.TestCase):
    def test_empty_inputs(self):
        # No orders is a vacuously feasible empty arrangement.
        self.assertTrue(solve_arrangement([], {}, {}, 0)["ok"])
        # An order with no resources is infeasible.
        self.assertFalse(solve_arrangement([order("o1", 1)], {}, {}, 0)["ok"])

    def test_local_stock_needs_no_transport_and_is_preferred(self):
        items = {"V1": item("V1", location=p.LOCKER_B)}
        sol = solve_arrangement([order("o1", 1)], items, {}, 0)
        self.assertTrue(sol["ok"])
        self.assertEqual(sol["assignments"]["o1"]["item_id"], "V1")
        self.assertEqual(sol["assignments"]["o1"]["route"], [])
        self.assertEqual(sol["trip_loads"], {})

    def test_direct_trip_routing(self):
        items = {"V1": item("V1", location=p.LOCKER_A)}
        trips = {"T1": trip("T1")}
        sol = solve_arrangement([order("o1", 1, slot=2)], items, trips, 0)
        self.assertTrue(sol["ok"])
        assn = sol["assignments"]["o1"]
        self.assertEqual(assn["item_id"], "V1")
        self.assertEqual([l["trip_id"] for l in assn["route"]], ["T1"])
        self.assertEqual(sol["trip_loads"]["T1"], ["V1"])

    def test_arrival_after_pickup_slot_rejected(self):
        items = {"V1": item("V1", location=p.LOCKER_A)}
        trips = {"T1": trip("T1", d=1, a=4)}
        sol = solve_arrangement([order("o1", 1, slot=3)], items, trips, 0)
        self.assertFalse(sol["ok"])

    def test_same_slot_arrival_equals_pickup_allowed(self):
        items = {"V1": item("V1", location=p.LOCKER_A)}
        trips = {"T1": trip("T1", d=1, a=3)}
        sol = solve_arrangement([order("o1", 1, slot=3)], items, trips, 0)
        self.assertTrue(sol["ok"])

    def test_capacity_is_shared_across_categories(self):
        items = {
            "V1": item("V1", "violin", location=p.LOCKER_A),
            "F1": item("F1", "flute", location=p.LOCKER_A),
        }
        trips = {"T1": trip("T1", cap=1)}
        orders = [
            order("o1", 1, category="violin", slot=5),
            order("o2", 2, category="flute", slot=5),
        ]
        sol = solve_arrangement(orders, items, trips, 0)
        # Two pieces but one shared slot -> cannot both move.
        self.assertFalse(sol["ok"])
        # With capacity 2 both fit.
        trips["T1"]["capacity"] = 2
        sol2 = solve_arrangement(orders, items, trips, 0)
        self.assertTrue(sol2["ok"])
        self.assertEqual(len(sol2["trip_loads"]["T1"]), 2)

    def test_two_orders_share_capacity_and_distinct_items(self):
        items = {"V1": item("V1"), "V2": item("V2")}
        trips = {"T1": trip("T1", cap=2)}
        orders = [order("o1", 1), order("o2", 2)]
        sol = solve_arrangement(orders, items, trips, 0)
        self.assertTrue(sol["ok"])
        assigned = {a["item_id"] for a in sol["assignments"].values()}
        self.assertEqual(assigned, {"V1", "V2"})

    def test_chain_transfer_same_slot_departure_allowed(self):
        # Three-node chain L0 -> L1 -> L2; the same-slot connection
        # (T1 arrives 2 == T2 departs 2) is schedulable and the order at L2
        # slot 3 is fulfilled by the two-leg route.
        items = {"V1": item("V1", location="L0")}
        trips = {
            "T1": trip("T1", "L0", "L1", d=0, a=2, cap=1),
            "T2": trip("T2", "L1", "L2", d=2, a=3, cap=1),
        }
        sol = solve_arrangement([order("o1", 1, locker="L2", slot=3)],
                                items, trips, 0)
        self.assertTrue(sol["ok"], sol)
        self.assertEqual([l["trip_id"] for l in sol["assignments"]["o1"]["route"]],
                         ["T1", "T2"])
        self.assertEqual(sol["trip_loads"]["T1"], ["V1"])
        self.assertEqual(sol["trip_loads"]["T2"], ["V1"])

    def test_chain_requires_arrival_before_departure(self):
        it = item("V1", location="L0")
        trips = {
            "T1": trip("T1", "L0", "L1", d=0, a=3, cap=1),
            "T2": trip("T2", "L1", "L2", d=2, a=4, cap=1),
        }
        routes = enumerate_item_routes(it, trips, now=0)
        # T1 arrives 3 after T2 departs 2 -> the two-leg connection is absent;
        # the item can only stay local at L0 or reach L1 directly via T1.
        self.assertEqual([r for r in routes if len(r["legs"]) == 2], [])
        self.assertNotIn("L2", [r["target"] for r in routes])
        sol = solve_arrangement([order("o1", 1, locker="L2", slot=4)],
                                {"V1": it}, trips, 0)
        self.assertFalse(sol["ok"])

    def test_overdue_fixed_shipment_excluded_until_eta(self):
        t = trip("T1", d=1, a=2, status=T_DEPARTED)
        items = {"V1": item("V1", state=I_TRANSIT, location=None, trip_id="T1")}
        # now=3 > arrive 2, no newer ETA -> resource unavailable.
        sol = solve_arrangement([order("o1", 1, slot=5)], items, {"T1": t}, 3)
        self.assertFalse(sol["ok"])
        # Newer ETA (arrive 6) makes it schedulable for slot >= 6.
        t["arrive_slot"] = 6
        sol = solve_arrangement([order("o1", 1, slot=6)], items, {"T1": t}, 3)
        self.assertTrue(sol["ok"])
        self.assertEqual(sol["assignments"]["o1"]["route"][0]["kind"], "fixed")

    def test_deterministic_canonical_choice(self):
        items = {"V2": item("V2"), "V1": item("V1")}
        trips = {"T1": trip("T1", cap=2)}
        orders = [order("o1", 1)]
        s1 = solve_arrangement(orders, items, trips, 0)
        s2 = solve_arrangement(orders, items, trips, 0)
        self.assertEqual(s1["assignments"], s2["assignments"])
        # Lexicographically smallest item id preferred among equal routes.
        self.assertEqual(s1["assignments"]["o1"]["item_id"], "V1")

    def test_random_small_instances_match_brute_force_oracle(self):
        rng = random.Random(20261204)

        def oracle_routes(iid, it, now_):
            """Independent exhaustive route enumeration (tuple of leg tids).

            Returns list of (target, arrival, scheduled_trip_tuple) where a
            fixed departed leg is carried as a ``"FIXED:<tid>"`` marker and
            consumes no new capacity.
            """
            out: List[tuple] = []
            if it["state"] == I_STOCK:
                loc = it["location"]
                out.append((loc, -1, ()))
                stack: List[tuple] = [(loc, None, ())]
                while stack:
                    l, arr, tids = stack.pop()
                    for t in trips_.values():
                        if t["status"] != T_SCHEDULED or t["trip_id"] in tids:
                            continue
                        if t["origin"] != l or int(t["depart_slot"]) < now_:
                            continue
                        if arr is not None and arr > int(t["depart_slot"]):
                            continue
                        ntids = tids + (t["trip_id"],)
                        out.append((t["destination"], int(t["arrive_slot"]), ntids))
                        stack.append((t["destination"], int(t["arrive_slot"]), ntids))
            elif it["state"] == I_TRANSIT:
                t = trips_.get(it["trip_id"])
                if not t or t["status"] != T_DEPARTED:
                    return []
                eff = int(t["arrive_slot"])
                if now_ > eff:
                    return []
                fixed_marker = ("FIXED:" + t["trip_id"],)
                out.append((t["destination"], eff, ()))  # fixed leg only
                # Continuation edges after the fixed leg.
                stack = [(t["destination"], eff, ())]
                while stack:
                    l, arr, tids = stack.pop()
                    for t2 in trips_.values():
                        if t2["status"] != T_SCHEDULED or t2["trip_id"] in tids:
                            continue
                        if t2["origin"] != l or int(t2["depart_slot"]) < now_:
                            continue
                        if arr > int(t2["depart_slot"]):
                            continue
                        ntids = tids + (t2["trip_id"],)
                        out.append((t2["destination"], int(t2["arrive_slot"]),
                                    fixed_marker + ntids))
                        stack.append((t2["destination"], int(t2["arrive_slot"]), ntids))
            return out

        def brute(orders_, items_, trips_, now_):
            opts_per_order = []
            for o in orders_:
                opts = []
                for iid, it in items_.items():
                    if it["category"] != o["category"]:
                        continue
                    for target, arr, legs in oracle_routes(iid, it, now_):
                        if target != o["locker_id"] or arr > int(o["slot"]):
                            continue
                        sched = tuple(x for x in legs if not x.startswith("FIXED:"))
                        opts.append((iid, sched))
                # De-duplicate identical (item, scheduled-route) options.
                opts = sorted(set(opts))
                opts_per_order.append(opts)
            if any(not opts for opts in opts_per_order):
                return False
            for combo in itertools.product(*opts_per_order):
                if len({c[0] for c in combo}) != len(combo):
                    continue
                loads: Dict[str, int] = {}
                ok = True
                for _iid, route in combo:
                    for tid in route:
                        loads[tid] = loads.get(tid, 0) + 1
                        if loads[tid] > int(trips_[tid]["capacity"]):
                            ok = False
                            break
                    if not ok:
                        break
                if ok:
                    return True
            return False

        for trial in range(120):
            n_items = rng.randint(1, 4)
            n_orders = rng.randint(1, 3)
            cats = ["violin", "flute"]
            items_: Dict[str, dict] = {}
            for k in range(n_items):
                iid = f"I{k:02d}"
                if rng.random() < 0.8:
                    items_[iid] = item(
                        iid, category=rng.choice(cats),
                        location=rng.choice(p.LOCKER_IDS), state=I_STOCK)
                else:
                    tid = f"T{rng.randint(0, 2)}"
                    items_[iid] = item(iid, category=rng.choice(cats),
                                       state=I_TRANSIT, location=None, trip_id=tid)
            trips_: Dict[str, dict] = {}
            for k in range(rng.randint(0, 3)):
                tid = f"T{k}"
                d = rng.randint(0, 3)
                trips_[tid] = trip(
                    tid, origin=rng.choice(p.LOCKER_IDS),
                    dest=rng.choice([l for l in p.LOCKER_IDS]),
                    d=d, a=d + rng.randint(1, 3), cap=rng.randint(1, 2),
                    status=rng.choice([T_SCHEDULED, T_SCHEDULED, T_DEPARTED]))
            # Fix in-transit items to reference existing departed trips.
            for it in items_.values():
                if it["state"] == I_TRANSIT:
                    dep = [t for t in trips_.values() if t["status"] == T_DEPARTED]
                    if not dep:
                        it["state"] = I_STOCK
                        it["location"] = p.LOCKER_A
                        it["trip_id"] = None
                    else:
                        t = rng.choice(dep)
                        it["trip_id"] = t["trip_id"]
            orders_ = [
                order(f"O{k}", k + 1, locker=rng.choice(p.LOCKER_IDS),
                      category=rng.choice(cats), slot=rng.randint(2, 8))
                for k in range(n_orders)
            ]
            now_ = rng.randint(0, 3)
            got = solve_arrangement(orders_, items_, trips_, now_)["ok"]
            want = brute(orders_, items_, trips_, now_)
            self.assertEqual(got, want,
                             f"trial {trial} mismatch\norders={orders_}\n"
                             f"items={items_}\ntrips={trips_}\nnow={now_}")


# ---------------------------------------------------------------------------
# Service-level test base
# ---------------------------------------------------------------------------

class ReservationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="anonlocker_res_")
        self.world = build_world(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.A = self.world.lockers[p.LOCKER_A]
        self.B = self.world.lockers[p.LOCKER_B]
        self.res = self.world.enable_reservation([p.LOCKER_A, p.LOCKER_B])
        self._n = 0

    def rid(self, prefix: str = "req") -> str:
        self._n += 1
        return f"{prefix}-{self._n:04d}"

    def student(self, sid: str) -> tuple[Student, dict]:
        s = Student(sid, self.world)
        pay = s.pay_deposit(100)
        self.assertTrue(pay.get("ok"), pay)
        issued = s.fetch_weekly_credential()
        self.assertTrue(issued.get("ok"), issued)
        return s, issued["credential"]

    def tag_of(self, cred: dict) -> str:
        return open_seal(cred, self.world.issuer_key.public_hex)["tag"]

    def inventory(self, rows: List[dict], rid: Optional[str] = None) -> dict:
        r = self.res.register_inventory(rows, request_id=rid or self.rid("inv"))
        self.assertTrue(r.get("ok"), r)
        return r

    def trips(self, rows: List[dict], rid: Optional[str] = None) -> dict:
        r = self.res.register_trips(rows, request_id=rid or self.rid("tr"))
        self.assertTrue(r.get("ok"), r)
        return r

    def book(self, s: Student, cred: dict, locker: str, category: str,
             slot: int, rid: Optional[str] = None) -> dict:
        return s.reserve_instrument(locker, category, slot,
                                    rid or self.rid("book"), cred)

    def advance(self, slots: int, rid: Optional[str] = None) -> dict:
        return self.res.advance_slots(slots, rid or self.rid("adv"))

    def two_cabinet_setup(self) -> None:
        """Classic pilot layout: two violins at A, one flute at B, one
        A->B trip cap 2 (slots 1->2)."""
        self.inventory([
            {"instrument_id": "V-A-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "V-A-2", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "F-B-1", "category": "flute", "locker_id": p.LOCKER_B},
        ])
        self.trips([
            {"trip_id": "T-AB", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 1, "arrive_slot": 2, "capacity": 2},
        ])


# ---------------------------------------------------------------------------
# Setup / validation / board
# ---------------------------------------------------------------------------

class TestSetupAndValidation(ReservationTestCase):
    def test_inventory_registration_and_idempotent_reregister(self):
        r = self.inventory([
            {"instrument_id": "I1", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        self.assertEqual(r["added"], ["I1"])
        r2 = self.res.register_inventory(
            [{"instrument_id": "I1", "category": "violin", "locker_id": p.LOCKER_A}],
            request_id=self.rid("inv2"))
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["added"], [])
        self.assertEqual(r2["unchanged"], ["I1"])

    def test_inventory_category_conflict(self):
        self.inventory([{"instrument_id": "I1", "category": "violin",
                         "locker_id": p.LOCKER_A}])
        r = self.res.register_inventory(
            [{"instrument_id": "I1", "category": "flute", "locker_id": p.LOCKER_A}],
            request_id=self.rid("invbad"))
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], p.INVENTORY_CATEGORY_CONFLICT)

    def test_inventory_rejects_bad_locker_and_fields(self):
        r = self.res.register_inventory(
            [{"instrument_id": "I1", "category": "violin", "locker_id": "mars"}],
            request_id=self.rid("invx"))
        self.assertEqual(r["reason"], p.UNKNOWN_LOCKER)
        r2 = self.res.register_inventory([{"instrument_id": "", "category": "v",
                                           "locker_id": p.LOCKER_A}],
                                         request_id=self.rid("invx2"))
        self.assertFalse(r2["ok"])

    def test_trip_spec_validation(self):
        bad_cases = [
            {"origin": p.LOCKER_A, "destination": p.LOCKER_A,
             "depart_slot": 1, "arrive_slot": 2, "capacity": 1},
            {"origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 3, "arrive_slot": 2, "capacity": 1},
            {"origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 0, "arrive_slot": 2, "capacity": 0},
            {"origin": "x", "destination": p.LOCKER_B,
             "depart_slot": 0, "arrive_slot": 2, "capacity": 1},
        ]
        for i, spec in enumerate(bad_cases):
            r = self.res.register_trip(spec, request_id=f"bad-trip-{i}")
            self.assertFalse(r["ok"], spec)
            self.assertIn(r["reason"], {p.BAD_SLOT, p.BAD_REQUEST, p.UNKNOWN_LOCKER})

    def test_duplicate_trip_id_and_batch_atomicity(self):
        spec = {"trip_id": "T1", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                "depart_slot": 1, "arrive_slot": 2, "capacity": 1}
        self.assertTrue(self.res.register_trip(spec, request_id="t1")["ok"])
        dup = self.res.register_trip(spec, request_id="t1-dup")
        self.assertEqual(dup["reason"], p.TRIP_EXISTS)
        # A batch with one invalid spec must apply nothing.
        batch = self.res.register_trips([
            {"trip_id": "T2", "origin": p.LOCKER_B, "destination": p.LOCKER_A,
             "depart_slot": 3, "arrive_slot": 4, "capacity": 1},
            {"trip_id": "T3", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 9, "arrive_slot": 8, "capacity": 1},
        ], request_id="batch-bad")
        self.assertFalse(batch["ok"])
        self.assertNotIn("T2", self.res.admin_snapshot()["trips"])

    def test_board_shows_loads_stock_and_orders(self):
        self.two_cabinet_setup()
        s, c = self.student("board-stu")
        self.book(s, c, p.LOCKER_B, "violin", 5)
        board = self.res.board()
        self.assertEqual(board["current_slot"], 0)
        self.assertEqual(board["counts"]["items"], 3)
        t = next(t for t in board["trips"] if t["trip_id"] == "T-AB")
        self.assertEqual(t["status"], T_SCHEDULED)
        self.assertEqual(t["current_load"], ["V-A-1"])
        self.assertEqual(t["load_count"], 1)
        self.assertFalse(t["overdue"])
        self.assertEqual(board["stock_by_locker"][p.LOCKER_B].get("flute"), 1)


# ---------------------------------------------------------------------------
# Booking admission rules + privacy
# ---------------------------------------------------------------------------

class TestBookingAdmission(ReservationTestCase):
    def test_booking_creates_order_and_concrete_arrangement(self):
        self.two_cabinet_setup()
        s, c = self.student("alice")
        r = self.book(s, c, p.LOCKER_B, "violin", 3, "book-alice")
        self.assertTrue(r["ok"], r)
        oid = r["order"]["order_id"]
        self.assertEqual(r["order"]["status"], O_ACTIVE)
        self.assertEqual(r["order"]["slot"], 3)
        self.assertEqual(r["preparation"]["assigned_item_id"], "V-A-1")
        self.assertEqual(r["preparation"]["trip_loads"]["T-AB"], ["V-A-1"])
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["orders"][oid]["tag"], self.tag_of(c))

    def test_one_live_order_per_credential(self):
        self.two_cabinet_setup()
        s, c = self.student("one-order")
        r1 = self.book(s, c, p.LOCKER_B, "violin", 3, "b1")
        self.assertTrue(r1["ok"])
        r2 = self.book(s, c, p.LOCKER_B, "violin", 4, "b2")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], p.ORDER_EXISTS)
        # After cancelling, the same credential may book again.
        cancel = s.cancel_reservation("c1", r1["order"]["order_id"], c)
        self.assertTrue(cancel["ok"], cancel)
        r3 = self.book(s, c, p.LOCKER_B, "flute", 6, "b3")
        self.assertTrue(r3["ok"], r3)

    def test_unknown_category_and_non_future_slot(self):
        self.inventory([{"instrument_id": "I1", "category": "violin",
                         "locker_id": p.LOCKER_A}])
        s, c = self.student("cat-stu")
        r = self.book(s, c, p.LOCKER_A, "organ", 5, "bad-cat")
        self.assertEqual(r["reason"], p.RESERVATION_UNKNOWN_CATEGORY)
        r2 = s.reserve_instrument(p.LOCKER_A, "violin", 0, "bad-slot", c)
        self.assertEqual(r2["reason"], p.SLOT_NOT_FUTURE)
        # Advance the clock: slot 1 is now current and cannot be booked either.
        self.advance(1, "adv1")
        r3 = s.reserve_instrument(p.LOCKER_A, "violin", 1, "bad-slot2", c)
        self.assertEqual(r3["reason"], p.SLOT_NOT_FUTURE)

    def test_forged_and_cross_week_credentials_rejected(self):
        self.two_cabinet_setup()
        s, c = self.student("auth-stu")
        forged = dict(c)
        forged["sig"] = "00" * 64
        r = self.res.create_reservation(forged, p.LOCKER_B, "violin", 3, "forged")
        self.assertEqual(r["reason"], p.BAD_CREDENTIAL)
        # A credential sealed for a different week: craft via issuer key? Use
        # the clock advance + new week credential path.
        self.world.clock.advance_week()
        rw = s.reserve_instrument(p.LOCKER_B, "violin", 3, "old-week", c)
        self.assertEqual(rw["reason"], p.WEEK_MISMATCH)

    def test_new_order_rejected_when_no_plan_for_all_orders(self):
        # Only one violin can reach B (one item, trip cap 1). First order books.
        self.inventory([
            {"instrument_id": "V1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "V2", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        self.trips([{"trip_id": "T1", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 1, "arrive_slot": 2, "capacity": 1}])
        s1, c1 = self.student("first")
        s2, c2 = self.student("second")
        r1 = self.book(s1, c1, p.LOCKER_B, "violin", 5, "b1")
        self.assertTrue(r1["ok"], r1)
        before = self.res.admin_snapshot()
        loads_before = list(before["trips"]["T1"]["planned_load"])
        r2 = self.book(s2, c2, p.LOCKER_B, "violin", 5, "b2")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], p.ORDER_PLAN_INFEASIBLE)
        # Rejection must not create an order or disturb the existing arrangement.
        after = self.res.admin_snapshot()
        self.assertEqual(len(after["orders"]), 1)
        self.assertEqual(after["trips"]["T1"]["planned_load"], loads_before)
        self.assertEqual(after["orders"][r1["order"]["order_id"]]["status"], O_ACTIVE)

    def test_booking_request_id_replay_and_conflict(self):
        self.two_cabinet_setup()
        s, c = self.student("idem-stu")
        req = "book-fixed-1"
        r1 = s.reserve_instrument(p.LOCKER_B, "violin", 3, req, c)
        self.assertTrue(r1["ok"], r1)
        r2 = s.reserve_instrument(p.LOCKER_B, "violin", 3, req, c)
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r2["order"]["order_id"], r1["order"]["order_id"])
        conflict = self.res.call({
            "op": "create_reservation", "request_id": req,
            "credential": c, "locker_id": p.LOCKER_B,
            "category": "flute", "slot": 4,
        })
        self.assertEqual(conflict["reason"], p.REQUEST_ID_CONFLICT)

    def test_student_views_are_private_projections(self):
        self.two_cabinet_setup()
        s1, c1 = self.student("private-a")
        s2, c2 = self.student("private-b")
        r1 = self.book(s1, c1, p.LOCKER_B, "violin", 3, "priv1")
        r2 = self.book(s2, c2, p.LOCKER_B, "flute", 6, "priv2")
        view1 = s1.my_reservations(c1)
        self.assertEqual(len(view1["orders"]), 1)
        self.assertEqual(view1["orders"][0]["order_id"], r1["order"]["order_id"])
        # No tag / other student's order in the projected JSON.
        blob = str(view1)
        self.assertNotIn(self.tag_of(c2), blob)
        self.assertNotIn(r2["order"]["order_id"], blob)
        # Direct get of someone else's order is refused without existence leak.
        other = s1.get_reservation(r2["order"]["order_id"], c1)
        self.assertEqual(other["reason"], p.NOT_ORDER_OWNER)
        missing = s1.get_reservation("rsv-does-not-exist", c1)
        self.assertEqual(missing["reason"], p.UNKNOWN_ORDER)


# ---------------------------------------------------------------------------
# Trip lifecycle / cabinet operations
# ---------------------------------------------------------------------------

class TestTripLifecycle(ReservationTestCase):
    def _book_one(self, slot: int = 3) -> tuple[Student, dict, dict]:
        self.two_cabinet_setup()
        s, c = self.student("trip-stu")
        r = self.book(s, c, p.LOCKER_B, "violin", slot, "book-trip")
        self.assertTrue(r["ok"], r)
        return s, c, r

    def test_depart_confirms_whole_manifest_and_moves_items(self):
        _s, _c, r = self._book_one()
        dep = self.res.depart_trip("T-AB", request_id="dep-1")
        self.assertTrue(dep["ok"], dep)
        self.assertEqual(dep["status"], T_DEPARTED)
        self.assertEqual(dep["manifest"], ["V-A-1"])
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["trips"]["T-AB"]["status"], T_DEPARTED)
        self.assertEqual(snap["trips"]["T-AB"]["manifest"], ["V-A-1"])
        self.assertEqual(snap["items"]["V-A-1"]["state"], I_TRANSIT)
        self.assertEqual(snap["items"]["V-A-1"]["trip_id"], "T-AB")
        self.assertIsNone(snap["items"]["V-A-1"]["location"])
        # The still-at-A item is untouched.
        self.assertEqual(snap["items"]["V-A-2"]["state"], I_STOCK)
        self.assertEqual(snap["items"]["V-A-2"]["location"], p.LOCKER_A)

    def test_depart_and_receive_each_happen_once_with_replay(self):
        self._book_one()
        dep1 = self.res.depart_trip("T-AB", request_id="dep-x")
        dep2 = self.res.depart_trip("T-AB", request_id="dep-y")
        self.assertFalse(dep2["ok"])
        self.assertEqual(dep2["reason"], p.TRIP_ALREADY_DEPARTED)
        dep_rep = self.res.depart_trip("T-AB", request_id="dep-x")
        self.assertTrue(dep_rep.get("replayed"))
        self.assertEqual(dep_rep["manifest"], dep1["manifest"])

        rec1 = self.res.receive_trip("T-AB", request_id="rec-x")
        self.assertTrue(rec1["ok"], rec1)
        self.assertEqual(rec1["actual_received"], ["V-A-1"])
        rec2 = self.res.receive_trip("T-AB", request_id="rec-y")
        self.assertEqual(rec2["reason"], p.TRIP_ALREADY_RECEIVED)
        rec_rep = self.res.receive_trip("T-AB", request_id="rec-x")
        self.assertTrue(rec_rep.get("replayed"))
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["items"]["V-A-1"]["state"], I_STOCK)
        self.assertEqual(snap["items"]["V-A-1"]["location"], p.LOCKER_B)

    def test_receipt_must_match_manifest(self):
        self._book_one()
        self.res.depart_trip("T-AB", request_id="dep-m")
        r = self.res.receive_trip("T-AB", received_item_ids=["V-A-1", "V-A-2"],
                                  request_id="rec-bad")
        self.assertEqual(r["reason"], p.TRIP_RECEIPT_MISMATCH)
        # Nothing received yet.
        self.assertEqual(self.res.admin_snapshot()["trips"]["T-AB"]["status"], T_DEPARTED)

    def test_depart_after_window_marks_missed_and_rejects(self):
        self._book_one(slot=6)
        self.advance(2, "adv-past")  # current slot 2 > depart slot 1 -> sweep MISSED
        snap0 = self.res.admin_snapshot()
        self.assertEqual(snap0["trips"]["T-AB"]["status"], T_MISSED)
        dep = self.res.depart_trip("T-AB", request_id="dep-late")
        self.assertFalse(dep["ok"])
        self.assertIn(dep["reason"],
                      (p.TRIP_DEPARTURE_WINDOW_PASSED, p.TRIP_NOT_SCHEDULED))

    def test_capacity_exceeded_on_confirmed_load_rejected(self):
        self._book_one()
        # Add a third item at the origin cabinet so an over-capacity manifest
        # consists entirely of physically-present origin items.
        self.inventory([{"instrument_id": "V-A-3", "category": "violin",
                         "locker_id": p.LOCKER_A}])
        # White-box: the confirmed load must never exceed trip capacity; the
        # depart guard rejects an over-capacity whole-list confirmation.
        self.res._state["trips"]["T-AB"]["planned_load"] = [
            "V-A-1", "V-A-2", "V-A-3"]
        self.res._persist()
        dep = self.res.depart_trip("T-AB", request_id="dep-over")
        self.assertEqual(dep["reason"], p.TRIP_CAPACITY_EXCEEDED)
        self.assertEqual(self.res.admin_snapshot()["trips"]["T-AB"]["status"], T_SCHEDULED)

    def test_eta_update_requires_later_slot_and_records_history(self):
        self._book_one(slot=8)
        self.res.depart_trip("T-AB", request_id="dep-eta")
        bad = self.res.update_trip_eta("T-AB", 2, request_id="eta-bad")
        self.assertEqual(bad["reason"], p.ETA_NOT_LATER)
        ok = self.res.update_trip_eta("T-AB", 6, request_id="eta-ok")
        self.assertTrue(ok["ok"], ok)
        t = self.res.admin_snapshot()["trips"]["T-AB"]
        self.assertEqual(t["arrive_slot"], 6)
        self.assertEqual(len(t["eta_history"]), 1)
        # A received trip cannot take an ETA.
        self.res.receive_trip("T-AB", request_id="rec-eta")
        again = self.res.update_trip_eta("T-AB", 9, request_id="eta-after")
        self.assertEqual(again["reason"], p.TRIP_ALREADY_RECEIVED)

    def test_cancel_scheduled_trip_before_departure(self):
        self._book_one(slot=6)
        r = self.res.cancel_trip("T-AB", request_id="cancel-t")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.res.admin_snapshot()["trips"]["T-AB"]["status"], T_CANCELLED)
        # Items never left origin.
        self.assertEqual(self.res.admin_snapshot()["items"]["V-A-1"]["location"],
                         p.LOCKER_A)
        again = self.res.cancel_trip("T-AB", request_id="cancel-t2")
        self.assertEqual(again["reason"], p.TRIP_NOT_SCHEDULED)


# ---------------------------------------------------------------------------
# Slot expiry + greedy protection
# ---------------------------------------------------------------------------

class TestExpiryAndProtection(ReservationTestCase):
    def test_order_expires_when_pickup_slot_passes(self):
        self.two_cabinet_setup()
        s, c = self.student("exp-stu")
        r = self.book(s, c, p.LOCKER_B, "violin", 2, "book-exp")
        oid = r["order"]["order_id"]
        adv = self.advance(3, "adv-exp")  # slot 3 > order slot 2
        self.assertIn(oid, adv["expired_orders"])
        view = s.get_reservation(oid, c)
        self.assertEqual(view["order"]["status"], O_EXPIRED)
        pk = s.pickup_reserved_at(self.B, oid, "pick-exp", c)
        self.assertEqual(pk["reason"], p.ORDER_EXPIRED)
        # Credential was never claimed.
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c)))

    def test_greedy_protection_keeps_earlier_orders_in_acceptance_order(self):
        # B has one local violin (early order); A has one violin only movable
        # via the cap-1 trip (later order). The trip is missed.
        self.inventory([
            {"instrument_id": "VB", "category": "violin", "locker_id": p.LOCKER_B},
            {"instrument_id": "VA", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        self.trips([{"trip_id": "T1", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 1, "arrive_slot": 2, "capacity": 1}])
        s1, c1 = self.student("early")
        s2, c2 = self.student("late")
        o1 = self.book(s1, c1, p.LOCKER_B, "violin", 5, "o1")
        o2 = self.book(s2, c2, p.LOCKER_B, "violin", 5, "o2")
        # Acceptance sequence is monotonic with booking order (trip registration
        # also advances the global seq, so compare relative order).
        self.assertLess(o1["order"]["seq"], o2["order"]["seq"])
        adv = self.advance(2, "adv-miss")  # T1 departure slot 1 passed
        kept = adv["replan"]["kept_order_ids"]
        dropped = adv["replan"]["unfulfillable"]
        self.assertEqual(kept, [o1["order"]["order_id"]])
        self.assertEqual([u["order_id"] for u in dropped], [o2["order"]["order_id"]])
        v1 = s1.get_reservation(o1["order"]["order_id"], c1)
        v2 = s2.get_reservation(o2["order"]["order_id"], c2)
        self.assertEqual(v1["order"]["status"], O_ACTIVE)
        self.assertEqual(v2["order"]["status"], O_UNFULFILLABLE)
        self.assertEqual(v2["order"]["notice"]["kind"], "UNFULFILLABLE")
        # The kept early order still holds its local item arrangement.
        self.assertEqual(
            self.res.admin_snapshot()["orders"][o1["order"]["order_id"]]["assigned_item_id"],
            "VB")

    def test_all_orders_unfulfillable_when_no_transport_remains(self):
        self.inventory([{"instrument_id": "V1", "category": "violin",
                         "locker_id": p.LOCKER_A}])
        self.trips([{"trip_id": "T1", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 1, "arrive_slot": 2, "capacity": 1}])
        s, c = self.student("doomed")
        o = self.book(s, c, p.LOCKER_B, "violin", 5, "o")
        adv = self.advance(2, "adv-miss2")
        self.assertEqual(adv["replan"]["kept_order_ids"], [])
        self.assertEqual(len(adv["replan"]["unfulfillable"]), 1)
        self.assertEqual(self.res.my_view(c)["orders"][0]["status"], O_UNFULFILLABLE)

    def test_cancel_trip_reprotects(self):
        self.inventory([{"instrument_id": "X1", "category": "flute",
                         "locker_id": p.LOCKER_A}])
        self.trips([{"trip_id": "TC", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 3, "arrive_slot": 4, "capacity": 1}])
        s, c = self.student("cancel-trip-stu")
        o = self.book(s, c, p.LOCKER_B, "flute", 6, "o")
        r = self.res.cancel_trip("TC", request_id="ct")
        self.assertEqual(r["replan"]["kept_order_ids"], [])
        self.assertEqual(self.res.my_view(c)["orders"][0]["status"], O_UNFULFILLABLE)
        # The item is still in A stock and can serve a NEW order targeting A.
        s2, c2 = self.student("local-again")
        o2 = self.book(s2, c2, p.LOCKER_A, "flute", 7, "o2")
        self.assertTrue(o2["ok"], o2)
        self.assertEqual(o2["preparation"]["assigned_item_id"], "X1")

    def test_eta_update_can_restore_feasibility(self):
        self.inventory([{"instrument_id": "D1", "category": "cello",
                         "locker_id": p.LOCKER_A}])
        self.trips([{"trip_id": "TD", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 1, "arrive_slot": 2, "capacity": 1}])
        s, c = self.student("eta-stu")
        o = self.book(s, c, p.LOCKER_B, "cello", 8, "o")
        oid = o["order"]["order_id"]
        self.res.depart_trip("TD", request_id="depd")
        self.advance(3, "adv-overdue")  # now 3 > arrive 2 -> overdue
        self.assertTrue(self.res.board()["trips"][0]["overdue"])
        eta = self.res.update_trip_eta("TD", 7, request_id="eta1")
        self.assertEqual(eta["replan"]["kept_order_ids"], [oid])
        self.assertEqual(self.res.my_view(c)["orders"][0]["status"], O_ACTIVE)


# ---------------------------------------------------------------------------
# Reserved pickup through the cabinet
# ---------------------------------------------------------------------------

class TestReservedPickup(ReservationTestCase):
    def _ready_order(self, locker: str = p.LOCKER_B, category: str = "violin",
                     slot: int = 3, item_locker: str = p.LOCKER_A,
                     with_trip: bool = True) -> tuple[Student, dict, dict]:
        rows = [{"instrument_id": "P1", "category": category, "locker_id": item_locker}]
        self.inventory(rows)
        if with_trip and item_locker != locker:
            self.trips([{"trip_id": "TP", "origin": item_locker, "destination": locker,
                         "depart_slot": 1, "arrive_slot": 2, "capacity": 1}])
        s, c = self.student("pick-stu")
        r = self.book(s, c, locker, category, slot, "book-pick")
        self.assertTrue(r["ok"], r)
        oid = r["order"]["order_id"]
        if with_trip and item_locker != locker:
            dep = self.res.depart_trip("TP", request_id="dep-pick")
            self.assertTrue(dep["ok"], dep)
            rec = self.res.receive_trip("TP", request_id="rec-pick")
            self.assertTrue(rec["ok"], rec)
        # Move the slot clock to the agreed pickup slot (absolute grid).
        self.res.set_current_slot(slot, request_id=self.rid("set-slot"))
        return s, c, {"order_id": oid, "item_id": "P1"}

    def test_happy_pickup_uses_claim_wal_and_audit(self):
        s, c, ctx = self._ready_order()
        pk = s.pickup_reserved_at(self.B, ctx["order_id"], "pick-1", c)
        self.assertTrue(pk["ok"], pk)
        self.assertEqual(pk["instrument_id"], "P1")
        self.assertEqual(pk["reservation_id"], ctx["order_id"])
        # The weekly tag went through the Verifier CAS exactly once at B.
        tag = self.tag_of(c)
        claim = self.world.verifier.get_claim(tag)
        self.assertIsNotNone(claim)
        self.assertEqual(claim["locker_id"], p.LOCKER_B)
        # Signed BORROW WAL carries the reservation id and exact item.
        bodies = self.B.wal_bodies()
        borrows = [b for b in bodies if b["type"] == "BORROW"]
        self.assertEqual(len(borrows), 1)
        self.assertEqual(borrows[0]["reservation_id"], ctx["order_id"])
        self.assertEqual(borrows[0]["instrument_id"], "P1")
        # Issuer anonymous ledger + cross audit stay consistent.
        rec = self.world.issuer.get_record(tag)
        self.assertEqual(rec["state"], "BORROWED")
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]][:5])
        # Reservation order fulfilled and item out.
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["orders"][ctx["order_id"]]["status"], O_FULFILLED)
        self.assertEqual(snap["items"]["P1"]["state"], I_OUT)

    def test_pickup_request_replay_opens_once(self):
        s, c, ctx = self._ready_order()
        r1 = s.pickup_reserved_at(self.B, ctx["order_id"], "pick-fixed", c)
        self.assertTrue(r1["ok"], r1)
        r2 = s.pickup_reserved_at(self.B, ctx["order_id"], "pick-fixed", c)
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r2["event_id"], r1["event_id"])
        borrows = [b for b in self.B.wal_bodies()
                   if b.get("reservation_id") == ctx["order_id"]]
        self.assertEqual(len(borrows), 1)
        self.assertEqual(len(self.world.verifier.all_claims()), 1)
        # Same request id with changed content is a conflict.
        bad = self.B.reserved_pickup(c, "some-other-order",
                                     self.world.verifier, self.world.issuer,
                                     request_id="pick-fixed")
        self.assertEqual(bad["reason"], p.REQUEST_ID_CONFLICT)

    def test_pickup_too_early(self):
        self.two_cabinet_setup()
        s, c = self.student("early-pick")
        r = self.book(s, c, p.LOCKER_B, "violin", 5, "book-early")
        oid = r["order"]["order_id"]
        # No advance: current slot 0 < 5.
        pk = s.pickup_reserved_at(self.B, oid, "pick-early", c)
        self.assertEqual(pk["reason"], p.PICKUP_TOO_EARLY)
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c)))

    def test_goods_in_transit_failure_does_not_consume_credential(self):
        self.inventory([{"instrument_id": "P1", "category": "viola",
                        "locker_id": p.LOCKER_A}])
        self.trips([{"trip_id": "TP", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 1, "arrive_slot": 2, "capacity": 1}])
        s, c = self.student("transit-stu")
        r = self.book(s, c, p.LOCKER_B, "viola", 3, "book-transit")
        oid = r["order"]["order_id"]
        self.res.depart_trip("TP", request_id="dep-t")
        self.advance(3, "adv-transit")  # slot 3: pickup slot; trip overdue/unreceived
        pkf = s.pickup_reserved_at(self.B, oid, "pick-fail", c)
        self.assertEqual(pkf["reason"], p.GOODS_NOT_ARRIVED)
        # The weekly credential was NOT claimed / consumed.
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c)))
        # Receive the class, then retry with a fresh request id -> success.
        self.assertTrue(self.res.receive_trip("TP", request_id="rec-t")["ok"])
        pok = s.pickup_reserved_at(self.B, oid, "pick-ok", c)
        self.assertTrue(pok["ok"], pok)
        self.assertEqual(pok["instrument_id"], "P1")
        self.assertIsNotNone(self.world.verifier.get_claim(self.tag_of(c)))

    def test_pickup_at_wrong_cabinet_rejected(self):
        # Order targets B; item is local at B. Student presents at A.
        self.inventory([{"instrument_id": "P1", "category": "violin",
                         "locker_id": p.LOCKER_B}])
        s, c = self.student("wrong-cab")
        r = self.book(s, c, p.LOCKER_B, "violin", 2, "book-wrong")
        oid = r["order"]["order_id"]
        self.advance(2, "adv-wrong")
        pk = s.pickup_reserved_at(self.A, oid, "pick-wrong", c)
        self.assertFalse(pk["ok"])
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c)))

    def test_fulfilled_order_cannot_be_prepared_again(self):
        s, c, ctx = self._ready_order()
        self.assertTrue(s.pickup_reserved_at(self.B, ctx["order_id"], "p1", c)["ok"])
        again = self.res.prepare_pickup(self.tag_of(c), ctx["order_id"], p.LOCKER_B)
        self.assertEqual(again["reason"], p.ORDER_FULFILLED)

    def test_restart_both_services_then_replay_pickup(self):
        s, c, ctx = self._ready_order()
        r1 = s.pickup_reserved_at(self.B, ctx["order_id"], "pick-restart", c)
        self.assertTrue(r1["ok"], r1)
        ev = r1["event_id"]
        # Restart the reservation backend (reconciles from cabinet WALs).
        self.res = self.world.restart_reservation()
        # Restart the destination cabinet too.
        self.B = self.world.restart_locker(p.LOCKER_B)
        r2 = s.pickup_reserved_at(self.B, ctx["order_id"], "pick-restart", c)
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r2["event_id"], ev)
        borrows = [b for b in self.B.wal_bodies()
                   if b.get("reservation_id") == ctx["order_id"]]
        self.assertEqual(len(borrows), 1)
        # Valid reservations and arrived goods survive the restart.
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["orders"][ctx["order_id"]]["status"], O_FULFILLED)
        self.assertEqual(snap["items"]["P1"]["state"], I_OUT)


# ---------------------------------------------------------------------------
# Walk-in gating + returns (including swap integration)
# ---------------------------------------------------------------------------

class TestWalkInAndReturn(ReservationTestCase):
    def test_walkin_takes_stock_and_preserves_reservations(self):
        self.inventory([
            {"instrument_id": "G1", "category": "violin", "locker_id": p.LOCKER_B},
            {"instrument_id": "G2", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        s1, c1 = self.student("res-owner")
        r1 = self.book(s1, c1, p.LOCKER_B, "violin", 5, "book-g")
        self.assertEqual(r1["preparation"]["assigned_item_id"], "G1")
        s2, c2 = self.student("walkin-stu")
        wi = s2.walkin_borrow_at(self.B, category="violin", credential=c2)
        self.assertTrue(wi["ok"], wi)
        # Gate hands the first candidate and moves the reservation to the other.
        self.assertEqual(wi["instrument_id"], "G1")
        self.assertEqual(
            self.res.admin_snapshot()["orders"][r1["order"]["order_id"]]["assigned_item_id"],
            "G2")
        # The preserved reservation can still be picked at its slot.
        self.advance(5, "adv-g")
        pk = s1.pickup_reserved_at(self.B, r1["order"]["order_id"], "pick-g", c1)
        self.assertTrue(pk["ok"], pk)
        self.assertEqual(pk["instrument_id"], "G2")

    def test_walkin_without_stock_rejects_before_claim(self):
        self.inventory([{"instrument_id": "A1", "category": "violin",
                         "locker_id": p.LOCKER_A}])
        s, c = self.student("empty-b")
        wi = s.walkin_borrow_at(self.B, category="violin", credential=c)
        self.assertEqual(wi["reason"], p.NO_AVAILABLE_INSTRUMENT)
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c)))

    def test_walkin_that_would_break_reservation_rejected_then_cancel_allows(self):
        # Single item at B is the only possible fulfilment of an active order.
        self.inventory([{"instrument_id": "ONLY", "category": "violin",
                         "locker_id": p.LOCKER_B}])
        s1, c1 = self.student("holder-res")
        r1 = self.book(s1, c1, p.LOCKER_B, "violin", 5, "book-only")
        s2, c2 = self.student("intruder")
        wi = s2.walkin_borrow_at(self.B, category="violin", credential=c2)
        self.assertEqual(wi["reason"], p.WALKIN_RESERVATION_CONFLICT)
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c2)))
        # Reservation untouched.
        self.assertEqual(self.res.my_view(c1)["orders"][0]["status"], O_ACTIVE)
        # Cancel the reservation, then walk-in succeeds.
        self.assertTrue(s1.cancel_reservation("cancel-only",
                                               r1["order"]["order_id"], c1)["ok"])
        wi2 = s2.walkin_borrow_at(self.B, category="violin", credential=c2)
        self.assertTrue(wi2["ok"], wi2)
        self.assertEqual(wi2["instrument_id"], "ONLY")

    def test_credential_with_active_reservation_cannot_walkin(self):
        self.inventory([
            {"instrument_id": "G1", "category": "violin", "locker_id": p.LOCKER_B},
            {"instrument_id": "G2", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        s, c = self.student("double-path")
        self.book(s, c, p.LOCKER_B, "violin", 5, "book-dp")
        wi = s.walkin_borrow_at(self.B, category="violin", credential=c)
        self.assertEqual(wi["reason"], p.ORDER_ALREADY_ACTIVE)
        self.assertIsNone(self.world.verifier.get_claim(self.tag_of(c)))

    def test_return_stocks_actual_item_at_receiving_cabinet(self):
        self.inventory([{"instrument_id": "RT1", "category": "harp",
                         "locker_id": p.LOCKER_A}])
        s, c = self.student("return-stu")
        r = self.book(s, c, p.LOCKER_A, "harp", 2, "book-rt")
        self.advance(2, "adv-rt")
        pk = s.pickup_reserved_at(self.A, r["order"]["order_id"], "pick-rt", c)
        self.assertTrue(pk["ok"], pk)
        # Return at the OTHER cabinet by the actual item id.
        ret = self.B.return_item(c, self.world.issuer,
                                 presented_item_id="RT1", request_id="ret-rt")
        self.assertTrue(ret.get("ok"), ret)
        stock = self.res.admin_snapshot()["items"]["RT1"]
        self.assertEqual(stock["state"], I_STOCK)
        self.assertEqual(stock["location"], p.LOCKER_B)
        # Idempotent return replay does not duplicate anything.
        ret2 = self.B.return_item(c, self.world.issuer,
                                  presented_item_id="RT1", request_id="ret-rt")
        self.assertTrue(ret2.get("replayed"))

    def test_return_after_exchange_swap_stocks_swapped_item(self):
        """Full chain: two reserved pickups -> 2-cycle swap -> return the
        swapped-in physical id at the receiving cabinet; refund still works."""
        self.world.enable_exchange([p.LOCKER_A, p.LOCKER_B])
        self.inventory([
            {"instrument_id": "SW-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "SW-Y", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        ex = self.world.exchange
        cat = ex.register_catalog([
            {"instrument_id": "SW-X", "category": "violin"},
            {"instrument_id": "SW-Y", "category": "violin"},
        ], request_id="cat-sw")
        self.assertTrue(cat["ok"], cat)
        sa, ca = self.student("swap-a")
        sb, cb = self.student("swap-b")
        oa = self.book(sa, ca, p.LOCKER_A, "violin", 1, "book-sw-a")
        ob = self.book(sb, cb, p.LOCKER_B, "violin", 1, "book-sw-b")
        self.advance(1, "adv-sw")
        pa = sa.pickup_reserved_at(self.A, oa["order"]["order_id"], "pick-sw-a", ca)
        pb = sb.pickup_reserved_at(self.B, ob["order"]["order_id"], "pick-sw-b", cb)
        self.assertTrue(pa["ok"] and pb["ok"], (pa, pb))
        ia = sa.register_exchange_intent(["violin"], "int-sw-a", ca)
        ib = sb.register_exchange_intent(["violin"], "int-sw-b", cb)
        self.assertTrue(ia["ok"] and ib["ok"], (ia, ib))
        m = ex.match([ia["intent"]["intent_id"], ib["intent"]["intent_id"]],
                     request_id="match-sw")
        self.assertEqual(len(m["rings"]), 1, m)
        ring = m["rings"][0]
        self.assertTrue(sa.confirm_exchange_plan(ring["plan_id"], "conf-a", ca).get("ok"))
        last = sb.confirm_exchange_plan(ring["plan_id"], "conf-b", cb)
        self.assertTrue(last.get("settled"), last)
        # Alice now holds SW-Y; return it at B (the receiving cabinet).
        ret = sa.return_exchanged_at(self.B, "SW-Y", request_id="ret-sw", credential=ca)
        self.assertTrue(ret.get("ok"), ret)
        self.assertEqual(ret["instrument_id"], "SW-Y")
        self.assertEqual(ret.get("original_instrument_id"), "SW-X")
        stock = self.res.admin_snapshot()["items"]["SW-Y"]
        self.assertEqual(stock["state"], I_STOCK)
        self.assertEqual(stock["location"], p.LOCKER_B)
        # The signed receipt still refunds Alice's original deposit.
        refund = sa.refund_with_receipt(ret["receipt"])
        self.assertTrue(refund.get("ok"), refund)

    def test_legacy_borrow_unchanged_when_reservation_disabled(self):
        import shutil
        root = tempfile.mkdtemp(prefix="anonlocker_nores_")
        w = build_world(root)
        try:
            s = Student("legacy-stu", w)
            self.assertTrue(s.pay_deposit(100)["ok"])
            c = s.fetch_weekly_credential()["credential"]
            opened = s.borrow_at(w.lockers[p.LOCKER_A], c)
            self.assertTrue(opened["ok"], opened)
            # The reservation service exists but no locker is enabled.
            self.assertEqual(w.reservation.enabled_lockers(), [])
            self.assertEqual(w.reservation.admin_snapshot()["orders"], {})
            self.assertEqual(w.reservation.admin_snapshot()["items"], {})
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Cancellation / credential revocation
# ---------------------------------------------------------------------------

class TestCancellationAndRevocation(ReservationTestCase):
    def test_student_cancel_releases_and_replans(self):
        self.two_cabinet_setup()
        s, c = self.student("cancel-stu")
        r = self.book(s, c, p.LOCKER_B, "violin", 3, "book-cancel")
        oid = r["order"]["order_id"]
        cc = s.cancel_reservation("cancel-req", oid, c)
        self.assertTrue(cc["ok"], cc)
        self.assertEqual(cc["status"], O_CANCELLED)
        view = s.get_reservation(oid, c)
        self.assertEqual(view["order"]["status"], O_CANCELLED)
        # The trip load arrangement was regenerated without the cancelled order.
        self.assertEqual(self.res.admin_snapshot()["trips"]["T-AB"]["planned_load"], [])
        # Credential remains usable for a legacy walk-in at the enabled cabinet
        # only if stock gating allows; here V-A-1 is at A while B has F-B-1.
        wi = s.walkin_borrow_at(self.B, category="flute", credential=c)
        self.assertTrue(wi["ok"], wi)
        self.assertEqual(wi["instrument_id"], "F-B-1")

    def test_issuer_credential_cancellation_releases_reservation(self):
        self.two_cabinet_setup()
        s, c = self.student("revoke-stu")
        r = self.book(s, c, p.LOCKER_B, "violin", 3, "book-rev")
        oid = r["order"]["order_id"]
        result = s.cancel_deposit()
        self.assertTrue(result["ok"], result)
        rel = result.get("reservation", {})
        self.assertIn(oid, rel.get("released_order_ids", []))
        self.assertEqual(self.res.my_view(c)["orders"][0]["status"], O_CANCELLED)
        # The weekly tag is now revoked at the Verifier.
        self.assertTrue(self.world.verifier.is_revoked(self.tag_of(c)))
        # A later pickup is rejected as revoked/order inactive.
        pk = s.pickup_reserved_at(self.B, oid, "pick-after-revoke", c)
        self.assertFalse(pk["ok"])

    def test_cancel_unknown_or_foreign_order(self):
        self.two_cabinet_setup()
        s1, c1 = self.student("owner-c")
        s2, c2 = self.student("stranger-c")
        r1 = self.book(s1, c1, p.LOCKER_B, "violin", 3, "book-owner")
        foreign = s2.cancel_reservation("cancel-foreign", r1["order"]["order_id"], c2)
        self.assertEqual(foreign["reason"], p.NOT_ORDER_OWNER)
        missing = s1.cancel_reservation("cancel-missing", "rsv-nope", c1)
        self.assertEqual(missing["reason"], p.UNKNOWN_ORDER)


# ---------------------------------------------------------------------------
# Boundary / privacy / demo script
# ---------------------------------------------------------------------------

class TestBoundaryAndDemo(ReservationTestCase):
    def test_full_world_passes_boundary_inspection(self):
        self.two_cabinet_setup()
        s, c = self.student("boundary-stu")
        r = self.book(s, c, p.LOCKER_B, "violin", 3, "book-boundary")
        oid = r["order"]["order_id"]
        self.res.depart_trip("T-AB", request_id="dep-b")
        self.res.receive_trip("T-AB", request_id="rec-b")
        self.res.set_current_slot(3, request_id=self.rid("set-b"))
        pk = s.pickup_reserved_at(self.B, oid, "pick-b", c)
        self.assertTrue(pk["ok"], pk)
        checks = inspect_boundary(self.world)
        failed = [c["name"] for c in checks if not c["ok"]]
        self.assertEqual(failed, [], f"boundary failures: {failed}")
        ok_src, detail = reservation_source_isolated()
        self.assertTrue(ok_src, detail)

    def test_reservation_store_has_no_identity_surface(self):
        self.two_cabinet_setup()
        s, c = self.student("identity-free")
        self.book(s, c, p.LOCKER_B, "violin", 3, "book-id")
        blob = b"".join(f.read_bytes() for f in self.res.dir.rglob("*") if f.is_file())
        for needle in (b"stu-", b"student_id", b"payment_token", b"deposit"):
            self.assertNotIn(needle, blob, f"reservation store leaks {needle!r}")
        # Every event is a validly signed reservation_event.
        self.assertTrue(self.res.event_bodies())
        self.assertTrue(all(b["kind"] == "reservation_event"
                            for b in self.res.event_bodies()))

    def test_demo_script_exits_zero_and_prints_success(self):
        script = ROOT / "run_reservation_demo.py"
        self.assertTrue(script.exists())
        proc = subprocess.run(
            [sys.executable, str(script)], cwd=str(ROOT),
            capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(proc.returncode, 0,
                         f"STDOUT:\n{proc.stdout[-6000:]}\nSTDERR:\n{proc.stderr[-6000:]}")
        self.assertIn("预约备货演示全部检查通过", proc.stdout)


# ---------------------------------------------------------------------------
# Concurrency / one-consistent-ordering
# ---------------------------------------------------------------------------

class TestReservationConcurrency(ReservationTestCase):
    def test_concurrent_bookings_never_exceed_shared_trip_capacity(self):
        # Four violins at A, one A->B trip with shared capacity 2, six
        # students racing to book B slot 5.  The service lock serializes the
        # global feasibility checks; exactly two orders can be accepted.
        self.inventory([
            {"instrument_id": f"CV-{i}", "category": "violin",
             "locker_id": p.LOCKER_A} for i in range(4)
        ])
        self.trips([{"trip_id": "TC", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
                     "depart_slot": 1, "arrive_slot": 2, "capacity": 2}])
        actors = [self.student(f"conc-{i}") for i in range(6)]
        results: List[dict] = [None] * 6
        barrier = threading.Barrier(6)

        def worker(i: int) -> None:
            s, c = actors[i]
            barrier.wait()
            results[i] = s.reserve_instrument(
                p.LOCKER_B, "violin", 5, f"conc-book-{i}", c)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "booking threads hung")
        ok = [r for r in results if r.get("ok")]
        rejected = [r for r in results if not r.get("ok")]
        self.assertEqual(len(ok), 2, results)
        self.assertEqual(len(rejected), 4)
        self.assertTrue(all(r["reason"] == p.ORDER_PLAN_INFEASIBLE for r in rejected))
        snap = self.res.admin_snapshot()
        active = [o for o in snap["orders"].values() if o["status"] == O_ACTIVE]
        self.assertEqual(len(active), 2)
        load = snap["trips"]["TC"]["planned_load"]
        self.assertEqual(len(load), 2)
        self.assertEqual(len(set(load)), 2)
        assigned = {o["assigned_item_id"] for o in active}
        self.assertEqual(len(assigned), 2)

    def test_concurrent_depart_confirms_exactly_once(self):
        self.two_cabinet_setup()
        s, c = self.student("race-dep")
        r = self.book(s, c, p.LOCKER_B, "violin", 5, "book-race")
        self.assertTrue(r["ok"], r)
        outcomes: List[dict] = []
        barrier = threading.Barrier(8)

        def worker(i: int) -> None:
            barrier.wait()
            outcomes.append(self.res.depart_trip("T-AB", request_id=f"race-dep-{i}"))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        wins = [o for o in outcomes if o.get("ok")]
        self.assertEqual(len(wins), 1, outcomes)
        losers = [o for o in outcomes if not o.get("ok")]
        self.assertTrue(all(o["reason"] == p.TRIP_ALREADY_DEPARTED for o in losers))
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["trips"]["T-AB"]["status"], T_DEPARTED)
        self.assertEqual(len(snap["trips"]["T-AB"]["manifest"]), 1)
        depart_events = [e for e in self.res.event_bodies()
                         if e.get("type") == "TRIP_DEPARTED" and e.get("trip_id") == "T-AB"]
        self.assertEqual(len(depart_events), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
