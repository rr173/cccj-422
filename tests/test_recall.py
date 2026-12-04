"""End-to-end and invariant tests for the recall-by-item-number (召回)
subsystem added on top of the anonymous borrowing / exchange / reservation
simulation.

The pilot world enables BOTH exchange and reservation on lockers A and B and
processes registered physical items only.

Run with:  python3 run_tests.py
or:        python3 -m unittest tests.test_recall -v
Isolated:  python3 -I -m unittest tests.test_recall -v
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import (  # noqa: E402
    inspect_boundary, recall_source_isolated,
)
from anonlocker.codec import open_seal  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402


class RecallTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="anonlocker_recall_")
        self.world = build_world(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.A = self.world.lockers[p.LOCKER_A]
        self.B = self.world.lockers[p.LOCKER_B]
        self.res = self.world.enable_reservation([p.LOCKER_A, p.LOCKER_B])
        self.ex = self.world.enable_exchange([p.LOCKER_A, p.LOCKER_B])
        self.rc = self.world.recall
        self._n = 0

    def rid(self, prefix: str = "req") -> str:
        self._n += 1
        return f"{prefix}-{self._n:04d}"

    # ------------------------------------------------------------- builders
    def student(self, sid: str) -> Tuple[Student, dict]:
        s = Student(sid, self.world, name=sid)
        pay = s.pay_deposit(100)
        self.assertTrue(pay.get("ok"), pay)
        issued = s.fetch_weekly_credential()
        self.assertTrue(issued.get("ok"), issued)
        return s, issued["credential"]

    def tag_of(self, cred: dict) -> str:
        return open_seal(cred, self.world.issuer_key.public_hex)["tag"]

    def register_items(self, rows: List[Dict[str, str]],
                       catalog: bool = True,
                       rid: Optional[str] = None) -> dict:
        """Register rows in the reservation inventory and (by default) the
        exchange catalog with the same category."""
        inv = self.res.register_inventory(rows, request_id=rid or self.rid("inv"))
        self.assertTrue(inv.get("ok"), inv)
        if catalog:
            cat = self.ex.register_catalog(
                [{"instrument_id": r["instrument_id"], "category": r["category"]}
                 for r in rows],
                request_id=self.rid("cat"),
            )
            self.assertTrue(cat.get("ok"), cat)
        return inv

    def item(self, iid: str) -> Dict[str, Any]:
        return self.res.admin_snapshot()["items"][iid]

    def recall(self, iid: str, reason: str = "排练前发现故障",
               rid: Optional[str] = None) -> Dict[str, Any]:
        return self.rc.call({
            "op": "register_recall",
            "request_id": rid or self.rid("rc"),
            "item_id": iid,
            "reason": reason,
        })

    def case_view(self, recall_id: str) -> Dict[str, Any]:
        r = self.rc.get_case(recall_id)
        self.assertTrue(r.get("ok"), r)
        return r["recall"]

    def borrow_walkin(self, s: Student, locker: Any,
                      category: Optional[str] = None,
                      cred: Optional[dict] = None) -> dict:
        return s.walkin_borrow_at(locker, category=category, credential=cred)

    def make_swap_ring(self, a: Student, ca: dict, a_item: str, a_wants: List[str],
                       b: Student, cb: dict, b_item: str, b_wants: List[str],
                       match_rid: Optional[str] = None) -> Tuple[str, List[dict]]:
        """Register two opposite-category intents and match a 2-cycle."""
        ia = a.register_exchange_intent(a_wants, self.rid("int-a"), ca)
        self.assertTrue(ia.get("ok"), ia)
        ib = b.register_exchange_intent(b_wants, self.rid("int-b"), cb)
        self.assertTrue(ib.get("ok"), ib)
        m = self.ex.call({
            "op": "match",
            "request_id": match_rid or self.rid("match"),
            "intent_ids": [ia["intent"]["intent_id"], ib["intent"]["intent_id"]],
        })
        self.assertTrue(m.get("ok") and len(m["rings"]) == 1, m)
        plan = m["rings"][0]
        return plan["plan_id"], plan["members"]


# ---------------------------------------------------------------------------
# Registration / validation / idempotency
# ---------------------------------------------------------------------------

class TestRecallRegistration(RecallTestCase):
    def test_validation_errors(self):
        r = self.rc.call({"op": "register_recall", "request_id": self.rid(),
                           "item_id": "  ", "reason": "x"})
        self.assertEqual(r["reason"], p.MISSING_ITEM_ID)
        r2 = self.rc.call({"op": "register_recall", "request_id": self.rid(),
                            "item_id": "NOPE-1", "reason": "x"})
        self.assertEqual(r2["reason"], p.RECALL_ITEM_UNKNOWN)
        self.register_items([{"instrument_id": "I1", "category": "violin",
                             "locker_id": p.LOCKER_A}], catalog=False)
        # Inventory-only item without category conflict? category is present;
        # but exchange catalog absent is fine for recall.
        r3 = self.rc.call({"op": "register_recall", "request_id": self.rid(),
                            "item_id": "I1", "reason": "   "})
        self.assertEqual(r3["reason"], p.RECALL_REASON_REQUIRED)
        bad_op = self.rc.call({"op": "nope"})
        self.assertEqual(bad_op["reason"], p.RECALL_UNKNOWN_OP)

    def test_register_idempotent_replay_and_same_id_content_conflict(self):
        self.register_items([{"instrument_id": "R1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        req = "rc-fixed-1"
        first = self.rc.call({"op": "register_recall", "request_id": req,
                               "item_id": "R1", "reason": "琴码松动"})
        self.assertTrue(first["ok"], first)
        rcid = first["recall_id"]
        replay = self.rc.call({"op": "register_recall", "request_id": req,
                                "item_id": "R1", "reason": "琴码松动"})
        self.assertTrue(replay["ok"])
        self.assertTrue(replay.get("replayed"))
        self.assertEqual(replay["recall_id"], rcid)
        conflict = self.rc.call({"op": "register_recall", "request_id": req,
                                  "item_id": "R1", "reason": "不同原因"})
        self.assertEqual(conflict["reason"], p.REQUEST_ID_CONFLICT)
        # Only one case exists.
        snap = self.rc.admin_snapshot()
        self.assertEqual(len(snap["cases"]), 1)

    def test_open_case_blocks_duplicate_and_rerecall_after_repair(self):
        self.register_items([{"instrument_id": "R2", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        r1 = self.recall("R2", rid="rc-r2-1")
        self.assertTrue(r1["ok"], r1)
        rc1 = r1["recall_id"]
        dup = self.recall("R2", rid="rc-r2-dup")
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["reason"], p.RECALL_OPEN_EXISTS)
        self.assertEqual(dup["recall_id"], rc1)
        fix = self.rc.call({"op": "complete_repair", "request_id": "fix-r2",
                             "recall_id": rc1})
        self.assertTrue(fix["ok"], fix)
        # Same physical item may be recalled again under a new case number.
        r2 = self.recall("R2", reason="再次发现故障", rid="rc-r2-2")
        self.assertTrue(r2["ok"], r2)
        self.assertNotEqual(r2["recall_id"], rc1)
        self.assertEqual(self.rc.admin_snapshot()["item_open_case"]["R2"],
                         r2["recall_id"])

    def test_unknown_and_closed_case_repair_rules(self):
        self.assertEqual(self.rc.get_case("recall-missing")["reason"],
                         p.UNKNOWN_RECALL)
        self.assertEqual(
            self.rc.call({"op": "complete_repair", "request_id": "fx",
                           "recall_id": "recall-missing"})["reason"],
            p.UNKNOWN_RECALL)
        self.register_items([{"instrument_id": "R3", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        rcid = self.recall("R3", rid="rc-r3")["recall_id"]
        self.rc.call({"op": "complete_repair", "request_id": "fx-r3",
                      "recall_id": rcid})
        again = self.rc.call({"op": "complete_repair", "request_id": "fx-r3-2",
                               "recall_id": rcid})
        self.assertEqual(again["reason"], p.RECALL_CASE_CLOSED)


# ---------------------------------------------------------------------------
# Disposition: cabinet / transit / student
# ---------------------------------------------------------------------------

class TestDispositionAndBoard(RecallTestCase):
    def test_in_cabinet_item_shows_inspection_cabinet(self):
        self.register_items([{"instrument_id": "CAB-1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        r = self.recall("CAB-1", rid="rc-cab")
        self.assertTrue(r["ok"], r)
        view = r["recall"]
        self.assertEqual(view["phase"], "INSPECT_PENDING")
        self.assertEqual(view["disposition"]["kind"], "INSPECTION_CABINET")
        self.assertEqual(view["disposition"]["locker_id"], p.LOCKER_A)
        self.assertIn("待检柜", view["disposition"]["label"])
        it = self.item("CAB-1")
        self.assertEqual(it["state"], "RECALL_INSPECT")
        self.assertEqual(it["location"], p.LOCKER_A)
        self.assertEqual(it["recall_id"], view["recall_id"])
        board = self.rc.board()
        self.assertEqual(board["counts"]["cabinet_pending_inspection"], 1)
        listed = self.rc.list_cases(item_id="CAB-1")
        self.assertEqual(len(listed["cases"]), 1)

    def test_in_transit_item_shows_departed_trip_and_destination(self):
        self.register_items([
            {"instrument_id": "TRN-1", "category": "violin",
             "locker_id": p.LOCKER_A},
        ])
        self.res.register_trip(
            {"trip_id": "T-RC", "origin": p.LOCKER_A,
             "destination": p.LOCKER_B, "depart_slot": 1,
             "arrive_slot": 2, "capacity": 1},
            request_id=self.rid("trip"))
        s, c = self.student("transit-stu")
        bk = s.reserve_instrument(p.LOCKER_B, "violin", 3, self.rid("book"), c)
        self.assertTrue(bk["ok"], bk)
        self.assertEqual(bk["preparation"]["assigned_item_id"], "TRN-1")
        self.res.advance_slots(1, self.rid("adv"))
        dep = self.res.depart_trip("T-RC", request_id=self.rid("dep"))
        self.assertTrue(dep["ok"], dep)
        self.assertEqual(dep["manifest"], ["TRN-1"])

        r = self.recall("TRN-1", rid="rc-trn")
        self.assertTrue(r["ok"], r)
        disp = r["recall"]["disposition"]
        self.assertEqual(disp["kind"], "IN_TRANSIT")
        self.assertEqual(disp["trip_id"], "T-RC")
        self.assertEqual(disp["destination"], p.LOCKER_B)
        self.assertIn("T-RC", disp["label"])
        self.assertIn(p.LOCKER_B, disp["label"])
        # Departed transport facts are preserved.
        self.assertEqual(self.item("TRN-1")["state"], "IN_TRANSIT")
        self.assertEqual(self.res.board()["trips"][0]["current_load"], ["TRN-1"])
        board = self.rc.board()
        self.assertEqual(board["counts"]["in_transit"], 1)

    def test_issued_item_shows_awaiting_return_with_anonymous_tag(self):
        self.register_items([
            {"instrument_id": "STU-1", "category": "violin",
             "locker_id": p.LOCKER_A},
            {"instrument_id": "STU-2", "category": "violin",
             "locker_id": p.LOCKER_A},
        ])
        s, c = self.student("holder-stu")
        b = self.borrow_walkin(s, self.A, "violin", c)
        self.assertTrue(b["ok"], b)
        self.assertEqual(b["instrument_id"], "STU-1")  # lex smallest
        r = self.recall("STU-1", rid="rc-stu")
        view = r["recall"]
        self.assertEqual(view["phase"], "AWAITING_RETURN")
        disp = view["disposition"]
        self.assertEqual(disp["kind"], "STUDENT_RETURN")
        self.assertEqual(disp["tag"], self.tag_of(c))
        self.assertIn("待收回", disp["label"])
        board = self.rc.board()
        self.assertEqual(board["counts"]["awaiting_student_return"], 1)
        # The recall store itself never carries the real student id.
        blob = b"".join(f.read_bytes() for f in self.rc.dir.rglob("*") if f.is_file())
        self.assertNotIn(b"holder-stu", blob)


# ---------------------------------------------------------------------------
# Recall effects: stock / walk-in / planner / reservations / exchange
# ---------------------------------------------------------------------------

class TestRecallEffects(RecallTestCase):
    def test_recalled_cabinet_item_leaves_walkin_pool_and_lex_next_wins(self):
        self.register_items([
            {"instrument_id": "WK-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "WK-2", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        self.recall("WK-1", rid="rc-wk")
        s, c = self.student("walkin-after-recall")
        b = self.borrow_walkin(s, self.A, "violin", c)
        self.assertTrue(b["ok"], b)
        self.assertEqual(b["instrument_id"], "WK-2")
        # The quarantined item is never handed out.
        self.assertEqual(self.item("WK-1")["state"], "RECALL_INSPECT")

    def test_recalled_intransit_item_excluded_from_new_planning(self):
        self.register_items([
            {"instrument_id": "PL-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "PL-2", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        self.res.register_trips([
            {"trip_id": "T-FIX", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 1, "arrive_slot": 2, "capacity": 2},
            {"trip_id": "T-NEW", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 2, "arrive_slot": 3, "capacity": 2},
        ], request_id=self.rid("trips"))
        s, c = self.student("planner-stu")
        bk = s.reserve_instrument(p.LOCKER_B, "violin", 3, self.rid("book"), c)
        self.assertTrue(bk["ok"], bk)
        self.assertEqual(bk["preparation"]["assigned_item_id"], "PL-1")
        self.res.advance_slots(1, self.rid("adv"))
        self.res.depart_trip("T-FIX", request_id=self.rid("dep"))
        self.recall("PL-1", rid="rc-pl")
        order = self.res.admin_snapshot()["orders"][bk["order"]["order_id"]]
        # The survivor PL-2 is rerouted over the still-scheduled T-NEW.
        self.assertEqual(order["status"], "ACTIVE")
        self.assertEqual(order["assigned_item_id"], "PL-2")
        self.assertEqual(order["route"][-1]["trip_id"], "T-NEW")
        t_new = next(t for t in self.res.board()["trips"] if t["trip_id"] == "T-NEW")
        self.assertEqual(t_new["current_load"], ["PL-2"])
        # The departed fixed manifest still carries PL-1.
        t_fix = next(t for t in self.res.board()["trips"] if t["trip_id"] == "T-FIX")
        self.assertEqual(t_fix["status"], "DEPARTED")
        self.assertEqual(t_fix["current_load"], ["PL-1"])

    def test_scheduled_list_adjustment_and_acceptance_order_protection(self):
        self.register_items([
            {"instrument_id": "PR-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "PR-2", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        self.res.register_trip(
            {"trip_id": "T-PR", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 1, "arrive_slot": 2, "capacity": 2},
            request_id=self.rid("trip"))
        s1, c1 = self.student("prot-1")
        s2, c2 = self.student("prot-2")
        b1 = s1.reserve_instrument(p.LOCKER_B, "violin", 4, self.rid("b1"), c1)
        b2 = s2.reserve_instrument(p.LOCKER_B, "violin", 4, self.rid("b2"), c2)
        self.assertTrue(b1["ok"] and b2["ok"])
        o1, o2 = b1["order"]["order_id"], b2["order"]["order_id"]
        load_before = next(t for t in self.res.board()["trips"]
                           if t["trip_id"] == "T-PR")["current_load"]
        self.assertEqual(sorted(load_before), ["PR-1", "PR-2"])

        r = self.recall("PR-1", rid="rc-pr")
        self.assertTrue(r["ok"], r)
        replan = r["recall"]["reservation_replan"]
        snap = self.res.admin_snapshot()
        self.assertEqual(snap["orders"][o1]["status"], "ACTIVE")
        self.assertEqual(snap["orders"][o1]["assigned_item_id"], "PR-2")
        self.assertEqual(snap["orders"][o2]["status"], "UNFULFILLABLE")
        self.assertTrue(snap["orders"][o2].get("notice"))
        self.assertIn(o2, [u["order_id"] for u in replan["unfulfillable"]])
        load_after = next(t for t in self.res.board()["trips"]
                          if t["trip_id"] == "T-PR")["current_load"]
        self.assertEqual(load_after, ["PR-2"])  # recalled piece pulled off list
        # The unfulfillable student sees the private notice.
        view2 = s2.my_reservations(c2)
        own = [o for o in view2["orders"] if o["order_id"] == o2][0]
        self.assertEqual(own["status"], "UNFULFILLABLE")
        self.assertIsNotNone(own["notice"])

    def test_pending_swap_ring_with_recalled_item_invalidates_and_others_rejoin(self):
        self.register_items([
            {"instrument_id": "SW-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "SW-Y", "category": "flute", "locker_id": p.LOCKER_B},
            {"instrument_id": "SW-C", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        alice, ca = self.student("swap-alice")
        bob, cb = self.student("swap-bob")
        chen, cc = self.student("swap-chen")
        ba = self.borrow_walkin(alice, self.A, "violin", ca)
        self.assertEqual(ba["instrument_id"], "SW-X")
        bb = self.borrow_walkin(bob, self.B, "flute", cb)
        self.assertEqual(bb["instrument_id"], "SW-Y")

        plan_id, members = self.make_swap_ring(
            alice, ca, "SW-X", ["flute"], bob, cb, "SW-Y", ["violin"])
        self.assertEqual(self.ex.get_plan(ca, plan_id)["plan"]["status"], "PENDING")

        rc = self.recall("SW-X", rid="rc-swap")
        self.assertTrue(rc["ok"], rc)
        self.assertEqual(rc["recall"]["invalidated_plans"][0]["plan_id"], plan_id)
        plan = self.ex.admin_snapshot()["plans"][plan_id]
        self.assertEqual(plan["status"], "INVALID")
        self.assertEqual(plan["invalid_reason"], "recall")
        # Both PENDING intents were freed back to ACTIVE.
        snap = self.ex.admin_snapshot()
        intents = snap["intents"]
        alice_intent = snap["tag_intent"][self.tag_of(ca)]
        bob_intent = snap["tag_intent"][self.tag_of(cb)]
        self.assertEqual(intents[alice_intent]["status"], "ACTIVE")
        self.assertEqual(intents[bob_intent]["status"], "ACTIVE")

        # The recalled item's intent can no longer match.
        m_blocked = self.ex.call({
            "op": "match", "request_id": self.rid("match-blocked"),
            "intent_ids": [alice_intent, bob_intent],
        })
        skipped_reasons = {s["reason"] for s in m_blocked["skipped"]}
        self.assertIn(p.RECALL_ITEM_BLOCKED, skipped_reasons)
        self.assertEqual(m_blocked["rings"], [])

        # The other participant (bob, still holding SW-Y) can join a new ring
        # with a fresh partner chen holding SW-C; the ring settles.
        bc = self.borrow_walkin(chen, self.B, "violin", cc)
        self.assertEqual(bc["instrument_id"], "SW-C")
        ic = chen.register_exchange_intent(["flute"], self.rid("int-chen"), cc)
        self.assertTrue(ic.get("ok"), ic)
        m2 = self.ex.call({
            "op": "match", "request_id": self.rid("match-new"),
            "intent_ids": [bob_intent, ic["intent"]["intent_id"]],
        })
        self.assertTrue(m2["ok"] and len(m2["rings"]) == 1, m2)
        plan2 = m2["rings"][0]["plan_id"]
        for cred in (cb, cc):
            cf = self.ex.call({"op": "confirm_plan",
                                "request_id": self.rid("confirm"),
                                "credential": cred, "plan_id": plan2})
            self.assertTrue(cf.get("ok"), cf)
        settled = self.ex.get_plan(cb, plan2)["plan"]
        self.assertEqual(settled["status"], "SETTLED")
        due_bob = self.ex.current_due_item(self.tag_of(cb))
        self.assertEqual(due_bob["item_id"], "SW-C")

    def test_recall_blocks_new_exchange_intent(self):
        self.register_items([
            {"instrument_id": "IX-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "IX-F", "category": "flute", "locker_id": p.LOCKER_B},
        ])
        s, c = self.student("intent-blocked")
        b = self.borrow_walkin(s, self.A, "violin", c)
        self.assertEqual(b["instrument_id"], "IX-1")
        self.recall("IX-1", rid="rc-ix")
        r = s.register_exchange_intent(["flute"], self.rid("int-x"), c)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], p.RECALL_ITEM_BLOCKED)


# ---------------------------------------------------------------------------
# Trip receipt -> inspection -> repair -> re-recall
# ---------------------------------------------------------------------------

class TestTripReceiptAndRepair(RecallTestCase):
    def _depart_recalled_transit(self, iid: str = "TR-1") -> Tuple[str, str]:
        self.register_items([{"instrument_id": iid, "category": "violin",
                              "locker_id": p.LOCKER_A}])
        self.res.register_trip(
            {"trip_id": "T-R", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
             "depart_slot": 1, "arrive_slot": 2, "capacity": 1},
            request_id=self.rid("trip"))
        s, c = self.student("tr-stu")
        bk = s.reserve_instrument(p.LOCKER_B, "violin", 3, self.rid("book"), c)
        self.assertTrue(bk["ok"], bk)
        self.res.advance_slots(1, self.rid("adv"))
        dep = self.res.depart_trip("T-R", request_id=self.rid("dep"))
        self.assertTrue(dep["ok"], dep)
        rc = self.recall(iid, rid=self.rid("rc"))
        self.assertTrue(rc["ok"], rc)
        return rc["recall_id"], "T-R"

    def test_receipt_of_recalled_shipment_goes_directly_to_inspection(self):
        rcid, tid = self._depart_recalled_transit()
        recv = self.res.receive_trip(tid, request_id=self.rid("recv"))
        self.assertTrue(recv["ok"], recv)
        self.assertEqual(recv["recall_quarantined"], ["TR-1"])
        it = self.item("TR-1")
        self.assertEqual(it["state"], "RECALL_INSPECT")
        self.assertEqual(it["location"], p.LOCKER_B)
        view = self.case_view(rcid)
        self.assertEqual(view["disposition"]["kind"], "INSPECTION_CABINET")
        self.assertEqual(view["disposition"]["locker_id"], p.LOCKER_B)
        # Repair gate now open; confirm and restore at the destination cabinet.
        fix = self.rc.call({"op": "complete_repair", "request_id": self.rid("fix"),
                             "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)
        self.assertEqual(fix["restored_locker"], p.LOCKER_B)
        self.assertEqual(self.item("TR-1")["state"], "IN_STOCK")
        self.assertIsNone(self.item("TR-1").get("recall_id"))
        self.assertEqual(self.ex.catalog()["TR-1"].get("recall_id"), None)
        # Same physical item can be recalled again from the restored cabinet.
        rc2 = self.recall("TR-1", reason="复查仍有隐患", rid=self.rid("rc2"))
        self.assertTrue(rc2["ok"], rc2)
        self.assertNotEqual(rc2["recall_id"], rcid)
        self.assertEqual(self.case_view(rc2["recall_id"])["inspect_locker"],
                         p.LOCKER_B)

    def test_repair_before_takeover_rejected_then_return_takes_over(self):
        self.register_items([{"instrument_id": "RB-1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        s, c = self.student("repair-gate")
        b = self.borrow_walkin(s, self.A, "violin", c)
        self.assertTrue(b["ok"], b)
        rcid = self.recall("RB-1", rid="rc-rb")["recall_id"]
        blocked = self.rc.call({"op": "complete_repair",
                                 "request_id": self.rid("fix-early"),
                                 "recall_id": rcid})
        self.assertEqual(blocked["reason"], p.RECALL_NOT_TAKEN_OVER)
        self.assertEqual(blocked["disposition"]["kind"], "STUDENT_RETURN")
        self.assertEqual(self.case_view(rcid)["status"], "OPEN")
        self.assertEqual(self.item("RB-1")["state"], "OUT")
        # Normal return settles the borrowing and puts the item in inspection.
        ret = self.A.return_item(c, self.world.issuer,
                                 presented_item_id="RB-1",
                                 request_id=self.rid("ret"))
        self.assertTrue(ret["ok"], ret)
        self.assertTrue(ret.get("reservation_return", {}).get("recall_quarantined"))
        self.assertEqual(self.item("RB-1")["state"], "RECALL_INSPECT")
        fix = self.rc.call({"op": "complete_repair", "request_id": self.rid("fix"),
                            "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)
        self.assertEqual(fix["restored_locker"], p.LOCKER_A)

    def test_receipt_mismatch_rules_still_apply_to_recalled_manifest(self):
        rcid, tid = self._depart_recalled_transit()
        bad = self.res.receive_trip(tid, received_item_ids=["OTHER"],
                                      request_id=self.rid("recv-bad"))
        self.assertEqual(bad["reason"], p.TRIP_RECEIPT_MISMATCH)
        self.assertEqual(self.item("TR-1")["state"], "IN_TRANSIT")
        ok = self.res.receive_trip(tid, request_id=self.rid("recv-ok"))
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(self.item("TR-1")["state"], "RECALL_INSPECT")
        self.assertEqual(self.case_view(rcid)["disposition"]["kind"],
                         "INSPECTION_CABINET")


# ---------------------------------------------------------------------------
# Student private query + original-flow return / refund, incl. cross-week
# and revocation and swap precedence
# ---------------------------------------------------------------------------

class TestStudentQueryAndReturn(RecallTestCase):
    def test_query_is_private_and_reports_reason(self):
        self.register_items([
            {"instrument_id": "Q-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "Q-Y", "category": "violin", "locker_id": p.LOCKER_A},
        ])
        alice, ca = self.student("query-alice")
        bob, cb = self.student("query-bob")
        self.borrow_walkin(alice, self.A, "violin", ca)  # Q-X
        self.borrow_walkin(bob, self.A, "violin", cb)   # Q-Y
        self.recall("Q-X", reason="弦轴开裂", rid="rc-qx")
        qa = alice.recall_query(ca)
        self.assertTrue(qa["ok"], qa)
        self.assertTrue(qa["has_recalled_item_in_hand"])
        self.assertEqual(qa["recalls"][0]["reason"], "弦轴开裂")
        self.assertEqual(qa["recalls"][0]["item_id"], "Q-X")
        qb = bob.recall_query(cb)
        self.assertFalse(qb["has_recalled_item_in_hand"])
        self.assertEqual(qb["recalls"], [])
        forged = dict(ca)
        forged["sig"] = "00" * 64
        self.assertEqual(alice.recall_query(forged)["reason"], p.BAD_CREDENTIAL)

    def test_query_and_return_survive_week_rollover(self):
        self.register_items([{"instrument_id": "OW-1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        s, c1 = self.student("old-week")
        b = self.borrow_walkin(s, self.A, "violin", c1)
        self.assertEqual(b["instrument_id"], "OW-1")
        rcid = self.recall("OW-1", rid="rc-ow")["recall_id"]
        self.world.clock.advance_week()
        self.assertEqual(self.world.clock.week, 2)
        q = s.recall_query(c1)
        self.assertTrue(q["ok"], q)
        self.assertEqual(q["credential_week"], 1)
        self.assertFalse(q["week_still_current"])
        self.assertTrue(q["has_recalled_item_in_hand"])
        # The old credential still returns the originally owed item.
        ret = self.A.return_item(c1, self.world.issuer,
                                 presented_item_id="OW-1",
                                 request_id=self.rid("old-ret"))
        self.assertTrue(ret["ok"], ret)
        ref = s.refund_with_receipt(ret["receipt"])
        self.assertTrue(ref["ok"], ref)
        self.assertEqual(self.world.payment.deposit_status("old-week")["status"],
                         "NONE")
        view = s.recall_query(c1)
        action = [r for r in view["recalls"] if r["recall_id"] == rcid][0]
        self.assertEqual(action["my_action"], "RETURNED_TO_INSPECTION")
        fix = self.rc.call({"op": "complete_repair", "request_id": self.rid("fix"),
                             "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]])

    def test_query_and_return_survive_credential_revocation(self):
        self.register_items([{"instrument_id": "RV-1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        s, c = self.student("revoked-holder")
        self.borrow_walkin(s, self.A, "violin", c)
        self.recall("RV-1", rid="rc-rv")
        cancel = s.cancel_deposit()
        self.assertTrue(cancel["ok"], cancel)
        self.assertTrue(self.world.verifier.is_revoked(self.tag_of(c)))
        # Revoked ticket is useless for new claims but recall query still works.
        q = s.recall_query(c)
        self.assertTrue(q["ok"] and q["has_recalled_item_in_hand"], q)
        # And the original-flow return still settles the anonymous borrowing.
        ret = self.A.return_item(c, self.world.issuer,
                                 presented_item_id="RV-1",
                                 request_id=self.rid("rv-ret"))
        self.assertTrue(ret["ok"], ret)
        ref = s.refund_with_receipt(ret["receipt"])
        self.assertTrue(ref["ok"], ref)
        self.assertEqual(self.world.payment.used_receipt_count(), 1)

    def test_swap_actual_received_item_is_the_recall_target(self):
        self.register_items([
            {"instrument_id": "SWAP-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "SWAP-Y", "category": "flute", "locker_id": p.LOCKER_B},
        ])
        alice, ca = self.student("swap-recall-a")
        bob, cb = self.student("swap-recall-b")
        self.borrow_walkin(alice, self.A, "violin", ca)   # SWAP-X
        self.borrow_walkin(bob, self.B, "flute", cb)      # SWAP-Y
        plan_id, _ = self.make_swap_ring(
            alice, ca, "SWAP-X", ["flute"], bob, cb, "SWAP-Y", ["violin"],
            match_rid="match-swap-recall")
        conf_a = self.ex.call({"op": "confirm_plan", "request_id": "conf-a-sr",
                                "credential": ca, "plan_id": plan_id})
        self.assertTrue(conf_a["ok"], conf_a)
        self.assertFalse(conf_a.get("settled"))  # first confirmation only
        conf_b = self.ex.call({"op": "confirm_plan", "request_id": "conf-b-sr",
                                "credential": cb, "plan_id": plan_id})
        self.assertTrue(conf_b.get("ok") and conf_b.get("settled"), conf_b)
        deal = self.ex.admin_snapshot()["plans"][plan_id]["deal_id"]

        # SWAP-X is now actually in bob's hands; recall targets it.
        rc = self.recall("SWAP-X", rid="rc-swap-x")
        self.assertTrue(rc["ok"], rc)
        self.assertEqual(rc["recall"]["disposition"]["tag"], self.tag_of(cb))
        qb = bob.recall_query(cb)
        self.assertTrue(qb["has_recalled_item_in_hand"])
        self.assertEqual(qb["borrowing"]["current_due_item_id"], "SWAP-X")
        qa = alice.recall_query(ca)
        self.assertFalse(qa["has_recalled_item_in_hand"])
        self.assertEqual(qa["borrowing"]["current_due_item_id"], "SWAP-Y")

        # Bob returns the actually-received SWAP-X through the original flow;
        # the receipt preserves both the original pickup (SWAP-Y) and deal id.
        ret = bob.return_exchanged_at(self.A, "SWAP-X", self.rid("ret-swap"), cb)
        self.assertTrue(ret["ok"], ret)
        self.assertEqual(ret["instrument_id"], "SWAP-X")
        self.assertEqual(ret["original_instrument_id"], "SWAP-Y")
        self.assertEqual(ret["swap_deal_id"], deal)
        from anonlocker.codec import open_seal as _open
        receipt_body = _open(ret["receipt"], self.A.public_hex)
        self.assertEqual(receipt_body["instrument_id"], "SWAP-X")
        self.assertEqual(receipt_body["original_instrument_id"], "SWAP-Y")
        self.assertEqual(receipt_body["swap_deal_id"], deal)
        ref = bob.refund_with_receipt(ret["receipt"])
        self.assertTrue(ref["ok"], ref)
        self.assertEqual(self.item("SWAP-X")["state"], "RECALL_INSPECT")


# ---------------------------------------------------------------------------
# Recall replacement (换发)
# ---------------------------------------------------------------------------

class TestRecallReplacement(RecallTestCase):
    def _replacement_layout(self) -> Tuple[Student, dict, str, str, str]:
        """Faulty violin R-A-1 at A held by alice; three violins at B;
        one flute reservation at B that must keep being fulfillable."""
        self.register_items([
            {"instrument_id": "R-A-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "RP-B-1", "category": "violin", "locker_id": p.LOCKER_B},
            {"instrument_id": "RP-B-2", "category": "violin", "locker_id": p.LOCKER_B},
            {"instrument_id": "RP-B-3", "category": "violin", "locker_id": p.LOCKER_B},
            {"instrument_id": "RF-B-1", "category": "flute", "locker_id": p.LOCKER_B},
        ])
        # A live flute reservation at B (independent category) must survive.
        dave, cd = self.student("flute-reserver")
        bk = dave.reserve_instrument(p.LOCKER_B, "flute", 6,
                                      self.rid("book-flute"), cd)
        self.assertTrue(bk["ok"], bk)
        self.flute_order = bk["order"]["order_id"]
        alice, ca = self.student("replace-alice")
        b = self.borrow_walkin(alice, self.A, "violin", ca)
        self.assertEqual(b["instrument_id"], "R-A-1")
        rc = self.recall("R-A-1", rid="rc-rep-layout")
        self.assertTrue(rc["ok"], rc)
        self.rcid = rc["recall_id"]
        return alice, ca, "R-A-1", "RP-B-1", self.rcid

    def test_happy_replacement_lex_min_preserves_history_one_refund(self):
        alice, ca, old, new_expected, rcid = self._replacement_layout()
        rep = alice.recall_replace_at(self.B, old, "replace-1", ca)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["returned_item_id"], "R-A-1")
        self.assertEqual(rep["replacement_item_id"], "RP-B-1")  # lex smallest
        self.assertEqual(rep["candidates"], ["RP-B-1", "RP-B-2", "RP-B-3"])
        self.assertIn(self.flute_order, rep["preserved_orders"])
        self.assertIsNone(rep["receipt"])
        self.assertFalse(rep["deposit_settled"])
        self.assertTrue(rep["no_new_qualification"])

        # Cabinet WAL fact + delivery to Issuer.
        wal_events = [b for b in self.B.wal_bodies()
                      if b.get("type") == "RECALL_REPLACE"]
        self.assertEqual(len(wal_events), 1)
        we = wal_events[0]
        self.assertEqual(we["request_id"], "replace-1")
        self.assertEqual(we["recall_id"], rcid)
        self.assertEqual(we["recalled_item_id"], "R-A-1")
        self.assertEqual(we["instrument_id"], "RP-B-1")
        self.assertTrue(self.world.issuer.event_delivered(we["event_id"]))
        chain = self.world.issuer.get_record(self.tag_of(ca)).get("recall_replacements")
        self.assertEqual(len(chain), 1)

        # Physical / stock / holding state.
        self.assertEqual(self.item("R-A-1")["state"], "RECALL_INSPECT")
        self.assertEqual(self.item("R-A-1")["location"], p.LOCKER_B)
        self.assertEqual(self.item("RP-B-1")["state"], "OUT")
        self.assertEqual(self.item("RP-B-1")["held_tag"], self.tag_of(ca))
        due = self.ex.current_due_item(self.tag_of(ca))
        self.assertEqual(due["item_id"], "RP-B-1")
        self.assertEqual(due["original_item_id"], "R-A-1")

        # Deposit untouched; student query reflects the new due item + history.
        self.assertEqual(self.world.payment.deposit_status("replace-alice")["status"],
                         "HELD")
        q = alice.recall_query(ca)
        self.assertEqual(q["borrowing"]["current_due_item_id"], "RP-B-1")
        self.assertFalse(q["has_recalled_item_in_hand"])
        actions = {r["recall_id"]: r["my_action"] for r in q["recalls"]}
        self.assertEqual(actions[rcid], "REPLACED")
        history_actions = [h["action"] for h in q["borrowing"]["history"]]
        self.assertIn("BORROW", history_actions)
        self.assertIn("RECALL_REPLACEMENT", history_actions)
        self.assertNotIn("RETURN", history_actions)

        # Replay same request id/content -> original result, no second hand-over.
        rep2 = alice.recall_replace_at(self.B, old, "replace-1", ca)
        self.assertTrue(rep2["ok"])
        self.assertTrue(rep2.get("replayed"))
        self.assertEqual(rep2["event_id"], rep["event_id"])
        self.assertEqual(len([b for b in self.B.wal_bodies()
                              if b.get("type") == "RECALL_REPLACE"]), 1)
        # Same request id with changed content is rejected.
        conflict = alice.recall_replace_at(self.B, "RP-B-2", "replace-1", ca)
        self.assertEqual(conflict["reason"], p.REQUEST_ID_CONFLICT)

        # Later normal return of the NEW item settles the ORIGINAL borrowing;
        # the receipt carries the original pickup id and refunds once.
        ret = self.B.return_item(ca, self.world.issuer,
                                  presented_item_id="RP-B-1",
                                  request_id="final-return-1")
        self.assertTrue(ret["ok"], ret)
        self.assertEqual(ret["instrument_id"], "RP-B-1")
        self.assertEqual(ret["original_instrument_id"], "R-A-1")
        self.assertIsNone(ret["swap_deal_id"])
        ref = alice.refund_with_receipt(ret["receipt"])
        self.assertTrue(ref["ok"], ref)
        self.assertEqual(self.world.payment.deposit_status("replace-alice")["status"],
                         "NONE")
        replay_refund = alice.refund_with_receipt(ret["receipt"])
        self.assertEqual(replay_refund["reason"], p.RECEIPT_REPLAY)
        self.assertEqual(self.world.payment.used_receipt_count(), 1)

        # Repair the original faulty recall at the cabinet where it was handed
        # back (B); audit and boundary stay consistent.
        fix = self.rc.call({"op": "complete_repair", "request_id": "fix-rep",
                            "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)
        self.assertEqual(fix["restored_locker"], p.LOCKER_B)
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]][:5])
        checks = inspect_boundary(self.world)
        failed = [c["name"] for c in checks if not c["ok"]]
        self.assertEqual(failed, [], failed)

    def test_replacement_wrong_item_and_not_recalled(self):
        self.register_items([
            {"instrument_id": "W-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "W-2", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "W-B", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        alice, ca = self.student("wrong-rep")
        self.borrow_walkin(alice, self.A, "violin", ca)  # W-1
        self.recall("W-1", rid="rc-w")
        wrong = alice.recall_replace_at(self.B, "W-2", self.rid("rep-wrong"), ca)
        self.assertEqual(wrong["reason"], p.RECALL_ITEM_NOT_CURRENT_DUE)
        self.assertEqual(wrong["expected_item_id"], "W-1")
        forged = dict(ca)
        forged["sig"] = "00" * 64
        bad = self.B.recall_replace(forged, self.world.issuer, "W-1",
                                     request_id=self.rid("rep-bad"))
        self.assertEqual(bad["reason"], p.BAD_CREDENTIAL)

        # A different student's non-recalled item cannot be replaced against
        # alice's credential.
        bob, cb = self.student("not-recalled")
        self.borrow_walkin(bob, self.A, "violin", cb)  # W-2
        nr = bob.recall_replace_at(self.B, "W-2", self.rid("rep-nr"), cb)
        self.assertEqual(nr["reason"], p.RECALL_ITEM_NOT_RECALLED)

    def test_no_eligible_replacement_preserves_state_then_normal_return(self):
        # B has exactly one violin NB-B-1 which is the sole resource for an
        # active violin reservation at B slot 5 -> taking it breaks the order.
        self.register_items([
            {"instrument_id": "N-A-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "NB-B-1", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        dave, cd = self.student("nb-reserver")
        bk = dave.reserve_instrument(p.LOCKER_B, "violin", 5,
                                      self.rid("book-nb"), cd)
        self.assertTrue(bk["ok"], bk)
        alice, ca = self.student("no-rep-alice")
        self.borrow_walkin(alice, self.A, "violin", ca)  # N-A-1
        rcid = self.recall("N-A-1", rid="rc-n")["recall_id"]

        fail = alice.recall_replace_at(self.B, "N-A-1", self.rid("rep-fail"), ca)
        self.assertEqual(fail["reason"], p.RECALL_REPLACEMENT_CONFLICT)
        self.assertEqual(fail["candidates"], ["NB-B-1"])
        # Nothing changed.
        self.assertEqual(self.item("N-A-1")["state"], "OUT")
        self.assertEqual(self.item("NB-B-1")["state"], "IN_STOCK")
        self.assertEqual(self.case_view(rcid)["status"], "OPEN")
        self.assertEqual(len([b for b in self.B.wal_bodies()
                              if b.get("type") == "RECALL_REPLACE"]), 0)
        # Student may instead run the ordinary return.
        ret = self.A.return_item(ca, self.world.issuer,
                                 presented_item_id="N-A-1",
                                 request_id=self.rid("normal-ret"))
        self.assertTrue(ret["ok"], ret)
        ref = alice.refund_with_receipt(ret["receipt"])
        self.assertTrue(ref["ok"], ref)
        fix = self.rc.call({"op": "complete_repair", "request_id": self.rid("fix"),
                             "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)

    def test_no_same_category_stock_rejects_unavailable(self):
        self.register_items([
            {"instrument_id": "U-A-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "UF-B-1", "category": "flute", "locker_id": p.LOCKER_B},
        ])
        alice, ca = self.student("unavail-alice")
        self.borrow_walkin(alice, self.A, "violin", ca)
        self.recall("U-A-1", rid="rc-u")
        fail = alice.recall_replace_at(self.B, "U-A-1", self.rid("rep-u"), ca)
        self.assertEqual(fail["reason"], p.RECALL_REPLACEMENT_UNAVAILABLE)
        self.assertEqual(self.item("U-A-1")["state"], "OUT")

    def test_service_call_replace_entry_is_idempotent(self):
        self.register_items([
            {"instrument_id": "API-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "API-N", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        s, c = self.student("api-rep")
        self.borrow_walkin(s, self.A, "violin", c)
        self.recall("API-X", rid="rc-api")
        req = "api-replace-1"
        r1 = self.rc.call({"op": "replace_issue", "request_id": req,
                            "credential": c, "locker_id": p.LOCKER_B,
                            "presented_item_id": "API-X"})
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["replacement_item_id"], "API-N")
        r2 = self.rc.call({"op": "replace_issue", "request_id": req,
                            "credential": c, "locker_id": p.LOCKER_B,
                            "presented_item_id": "API-X"})
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r2["replacement_item_id"], "API-N")
        conflict = self.rc.call({"op": "replace_issue", "request_id": req,
                                  "credential": c, "locker_id": p.LOCKER_A,
                                  "presented_item_id": "API-X"})
        self.assertEqual(conflict["reason"], p.REQUEST_ID_CONFLICT)


# ---------------------------------------------------------------------------
# Restart / crash / late reports / concurrency / boundary / demo
# ---------------------------------------------------------------------------

class TestOrderingCrashAndBoundary(RecallTestCase):
    def test_restart_services_and_replay_replacement(self):
        self.register_items([
            {"instrument_id": "RS-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "RS-N", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        s, c = self.student("restart-rep")
        self.borrow_walkin(s, self.A, "violin", c)
        rcid = self.recall("RS-X", rid="rc-rs")["recall_id"]
        rep = s.recall_replace_at(self.B, "RS-X", "rep-rs-1", c)
        self.assertTrue(rep["ok"], rep)
        event_id = rep["event_id"]

        # Restart recall backend, reservation, exchange and the handling locker.
        self.world.restart_recall()
        self.world.restart_reservation()
        self.world.restart_exchange()
        self.world.restart_locker(p.LOCKER_B)
        self.rc = self.world.recall
        self.B = self.world.lockers[p.LOCKER_B]
        # The restarted cabinet re-attached the new recall coordinator.
        self.assertIs(self.B.recall, self.rc)
        sync = self.rc.reconcile_with_lockers()
        self.assertTrue(any(e["event_id"] == event_id
                           for e in sync["recall_replace_wal_events"]))
        # Same request id resend after restart -> original result.
        replay = s.recall_replace_at(self.B, "RS-X", "rep-rs-1", c)
        self.assertTrue(replay["ok"], replay)
        self.assertTrue(replay.get("replayed"))
        self.assertEqual(replay["event_id"], event_id)
        # Query and repair still work against reloaded state.
        q = s.recall_query(c)
        self.assertEqual(q["borrowing"]["current_due_item_id"], "RS-N")
        fix = self.rc.call({"op": "complete_repair", "request_id": "fix-rs",
                             "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)

    def test_offline_open_before_recall_counts_as_issued_after_reconcile(self):
        self.register_items([{"instrument_id": "OFF-1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        s, c = self.student("offline-open")
        self.world.links[p.LOCKER_A].set_online(False)
        b = self.borrow_walkin(s, self.A, "violin", c)
        self.assertTrue(b["ok"], b)  # opening + WAL durable even with link down
        self.assertTrue(b["delivery"]["errors"])
        self.assertFalse(self.world.issuer.event_delivered(b["event_id"]))
        # Recall still sees the item as issued (reservation OUT + WAL backstop).
        rc = self.recall("OFF-1", rid="rc-off")
        self.assertTrue(rc["ok"], rc)
        self.assertEqual(rc["recall"]["disposition"]["kind"], "STUDENT_RETURN")
        q = s.recall_query(c)
        self.assertTrue(q["has_recalled_item_in_hand"])
        # Reconnect and reconcile: the completed open fact is delivered and
        # audited; recall never turned it into stock.
        self.world.links[p.LOCKER_A].set_online(True)
        rec = self.A.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(rec["ok"], rec)
        self.assertTrue(self.world.issuer.event_delivered(b["event_id"]))
        self.assertEqual(self.item("OFF-1")["state"], "OUT")
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]][:5])

    def test_late_old_report_cannot_overwrite_repair_state(self):
        self.register_items([{"instrument_id": "LATE-1", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        s, c = self.student("late-report")
        self.borrow_walkin(s, self.A, "violin", c)
        rcid = self.recall("LATE-1", rid="rc-late")["recall_id"]
        ret = self.A.return_item(c, self.world.issuer,
                                 presented_item_id="LATE-1",
                                 request_id=self.rid("ret-late"))
        self.assertTrue(ret["ok"], ret)
        s.refund_with_receipt(ret["receipt"])
        fix = self.rc.call({"op": "complete_repair", "request_id": "fix-late",
                             "recall_id": rcid})
        self.assertTrue(fix["ok"], fix)
        self.assertEqual(self.item("LATE-1")["state"], "IN_STOCK")
        # Re-deliver the old RETURN envelope and re-run the stock hook: both
        # are deduped and must not move the repaired item back to inspection.
        return_env = [e for e in self.A.wal
                      if open_seal(e, self.A.public_hex).get("type") == "RETURN"][-1]
        redelivered = self.world.issuer.receive_event(return_env)
        self.assertTrue(redelivered.get("dedup"))
        again = self.res.accept_returned_item(
            "LATE-1", p.LOCKER_A, tag=self.tag_of(c),
            return_event_id=ret["return_event_id"])
        self.assertTrue(again.get("dedup"))
        self.assertEqual(self.item("LATE-1")["state"], "IN_STOCK")
        # A late repair confirmation for the closed case is rejected.
        late_fix = self.rc.call({"op": "complete_repair",
                                  "request_id": self.rid("fix-late-old"),
                                  "recall_id": rcid})
        self.assertEqual(late_fix["reason"], p.RECALL_CASE_CLOSED)

    def test_concurrent_register_same_item_exactly_one_case(self):
        self.register_items([{"instrument_id": "RACE-RC", "category": "violin",
                              "locker_id": p.LOCKER_A}])
        barrier = threading.Barrier(8)
        outcomes: List[dict] = []

        def worker(i: int) -> None:
            barrier.wait()
            outcomes.append(self.rc.call({
                "op": "register_recall",
                "request_id": f"race-rc-{i}",
                "item_id": "RACE-RC", "reason": "并发召回",
            }))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "threads hung")
        wins = [o for o in outcomes if o.get("ok")]
        losers = [o for o in outcomes if not o.get("ok")]
        self.assertEqual(len(wins), 1, outcomes)
        self.assertTrue(all(o["reason"] == p.RECALL_OPEN_EXISTS for o in losers))
        snap = self.rc.admin_snapshot()
        self.assertEqual(len(snap["cases"]), 1)
        self.assertEqual(snap["item_open_case"]["RACE-RC"], wins[0]["recall_id"])
        events = [e for e in self.rc.event_bodies() if e.get("type") == "RECALL_REGISTERED"]
        self.assertEqual(len(events), 1)

    def test_concurrent_replace_same_credential_exactly_one_handover(self):
        self.register_items([
            {"instrument_id": "RACE-X", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "RACE-N", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        s, c = self.student("race-replace")
        self.borrow_walkin(s, self.A, "violin", c)
        self.recall("RACE-X", rid="rc-race-rep")
        barrier = threading.Barrier(8)
        outcomes: List[dict] = []

        def worker(i: int) -> None:
            barrier.wait()
            outcomes.append(self.B.recall_replace(
                c, self.world.issuer, "RACE-X", request_id=f"race-rep-{i}"))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "threads hung")
        wins = [o for o in outcomes if o.get("ok")]
        losers = [o for o in outcomes if not o.get("ok")]
        self.assertEqual(len(wins), 1, outcomes)
        self.assertTrue(all(o["reason"] == p.RECALL_ITEM_NOT_CURRENT_DUE
                            for o in losers), outcomes)
        wal = [b for b in self.B.wal_bodies() if b.get("type") == "RECALL_REPLACE"]
        self.assertEqual(len(wal), 1)
        self.assertEqual(self.item("RACE-N")["state"], "OUT")
        self.assertEqual(self.item("RACE-X")["state"], "RECALL_INSPECT")

    def test_boundary_inspection_and_source_isolation_with_activity(self):
        self.register_items([
            {"instrument_id": "BND-1", "category": "violin", "locker_id": p.LOCKER_A},
            {"instrument_id": "BND-2", "category": "violin", "locker_id": p.LOCKER_B},
        ])
        s, c = self.student("boundary-recall")
        self.borrow_walkin(s, self.A, "violin", c)
        rcid = self.recall("BND-1", rid="rc-bnd")["recall_id"]
        rep = s.recall_replace_at(self.B, "BND-1", "rep-bnd", c)
        self.assertTrue(rep["ok"], rep)
        checks = inspect_boundary(self.world)
        failed = [c["name"] for c in checks if not c["ok"]]
        self.assertEqual(failed, [], f"boundary failures: {failed}")
        ok_src, detail = recall_source_isolated()
        self.assertTrue(ok_src, detail)
        blob = b"".join(f.read_bytes() for f in self.rc.dir.rglob("*") if f.is_file())
        for needle in (b"stu-", b"student_id", b"payment_token", b"deposit"):
            self.assertNotIn(needle, blob, f"recall store leaks {needle!r}")
        self.assertTrue(all(b["kind"] == "recall_event"
                            for b in self.rc.event_bodies()))
        self.rc.call({"op": "complete_repair", "request_id": "fix-bnd",
                       "recall_id": rcid})

    def test_demo_script_exits_zero_and_prints_success(self):
        script = ROOT / "run_recall_demo.py"
        self.assertTrue(script.exists())
        proc = subprocess.run(
            [sys.executable, str(script)], cwd=str(ROOT),
            capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(proc.returncode, 0,
                         f"STDOUT:\n{proc.stdout[-6000:]}\nSTDERR:\n{proc.stderr[-6000:]}")
        self.assertIn("召回演示全部检查通过", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
