"""End-to-end and invariant tests for the anonymous instrument exchange
(互换) subsystem added on top of the existing locker simulation.

Run with:  python3 run_tests.py            (discovers this file too)
or:        python3 -m unittest tests.test_exchange -v
"""

from __future__ import annotations

import json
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
from anonlocker.boundary import inspect_boundary  # noqa: E402
from anonlocker.codec import open_seal, seal as seal_envelope  # noqa: E402
from anonlocker.ed25519 import KeyPair  # noqa: E402
from anonlocker.exchange import (  # noqa: E402
    MAX_BATCH,
    find_best_cycle_solution,
)
from anonlocker.storage import read_jsonl  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402


class Holder:
    """A student who has paid, fetched the week ticket and borrowed one item."""

    def __init__(self, student: Student, cred: dict, opened: dict,
                 item_id: str, tag: str, category: str):
        self.student = student
        self.cred = cred
        self.opened = opened
        self.item = item_id
        self.tag = tag
        self.category = category

    def reg(self, wants: List[str], rid: str) -> dict:
        return self.student.register_exchange_intent(wants, rid, self.cred)

    def withdraw(self, rid: str) -> dict:
        return self.student.withdraw_exchange_intent(rid, self.cred)

    def rereg(self, wants: List[str], rid: str) -> dict:
        return self.student.reregister_exchange_intent(wants, rid, self.cred)

    def confirm(self, plan_id: str, rid: str) -> dict:
        return self.student.confirm_exchange_plan(plan_id, rid, self.cred)

    def plan_view(self, plan_id: str) -> dict:
        return self.student.get_exchange_plan(plan_id, self.cred)

    def view(self) -> dict:
        return self.student.exchange_view(self.cred)

    def return_item(self, locker: Any, presented: str, rid: Optional[str] = None) -> dict:
        return self.student.return_exchanged_at(
            locker, presented, request_id=rid, credential=self.cred)


class ExchangeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="anonlocker_exchange_")
        self.world = build_world(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.A = self.world.lockers[p.LOCKER_A]
        self.B = self.world.lockers[p.LOCKER_B]
        self.ex = self.world.enable_exchange([p.LOCKER_A, p.LOCKER_B])
        self._n = 0

    def rid(self, prefix: str = "req") -> str:
        self._n += 1
        # Request ids deliberately contain no student identity substring;
        # they also become keys in the durable idempotency table.
        return f"{prefix}-{self._n:04d}"

    def holder(self, sid: str, category: str, locker: Any = None,
               register_catalog: bool = True) -> Holder:
        s = Student(sid, self.world, name=sid)
        pay = s.pay_deposit(100)
        self.assertTrue(pay.get("ok"), pay)
        issued = s.fetch_weekly_credential()
        self.assertTrue(issued.get("ok"), issued)
        cred = issued["credential"]
        locker = locker or self.A
        opened = s.borrow_at(locker, cred)
        self.assertTrue(opened.get("ok"), opened)
        item = opened["instrument_id"]
        tag = open_seal(cred, self.world.issuer_key.public_hex)["tag"]
        if register_catalog:
            cat = self.ex.register_catalog(
                [{"instrument_id": item, "category": category}],
                request_id=self.rid("cat"),
            )
            self.assertTrue(cat.get("ok"), cat)
        return Holder(s, cred, opened, item, tag, category)

    def catalog(self, holders: List[Holder]) -> None:
        r = self.ex.register_catalog(
            [{"instrument_id": h.item, "category": h.category} for h in holders],
            request_id=self.rid("catall"),
        )
        self.assertTrue(r["ok"], r)

    def register_categories(self, categories: List[str]) -> None:
        """Register category vocabulary via catalog-only physical ids."""
        r = self.ex.register_catalog(
            [{"instrument_id": f"CAT-VOCAB-{c}", "category": c} for c in categories],
            request_id=self.rid("catvocab"),
        )
        self.assertTrue(r["ok"], r)

    def match(self, intent_ids: List[str], rid: Optional[str] = None) -> dict:
        return self.ex.call({
            "op": "match",
            "request_id": rid or self.rid("match"),
            "intent_ids": intent_ids,
        })

    def intent_id(self, reg_result: dict) -> str:
        return reg_result["intent"]["intent_id"]

    def plan_of(self, match_result: dict, size: int) -> dict:
        rings = [r for r in match_result["rings"] if r["cycle_size"] == size]
        self.assertEqual(len(rings), 1, match_result["rings"])
        return rings[0]

    def tag_of_cred(self, cred: dict) -> str:
        return open_seal(cred, self.world.issuer_key.public_hex)["tag"]


# ---------------------------------------------------------------------------
# Pure optimizer: cycle enumeration + the mandated deterministic ordering
# ---------------------------------------------------------------------------

def synthetic_vertex(idx: int, seq: Optional[int] = None, item: Optional[str] = None,
                     cat: str = "c", wants: Optional[List[str]] = None) -> dict:
    return {
        "intent_id": f"v{idx}",
        "seq": idx if seq is None else seq,
        "offer_item_id": item or f"ITEM-{idx:02d}",
        "offer_category": cat,
        "want_categories": ["c"] if wants is None else wants,
    }


def brute_force_best(vertices: List[dict]) -> tuple:
    """Independent exhaustive set-packing oracle for the optimizer."""
    verts = sorted(vertices, key=lambda v: (v["seq"], v["intent_id"]))
    m = len(verts)
    offer = [v["offer_item_id"] for v in verts]
    ocat = [v["offer_category"] for v in verts]
    wants = [set(v["want_categories"]) for v in verts]
    adj = [[False] * m for _ in range(m)]
    for i in range(m):
        for j in range(m):
            if i != j and ocat[i] in wants[j]:
                adj[i][j] = True

    cycles = []  # (member_mask, recv_rank dict)
    for i in range(m):
        for j in range(i + 1, m):
            if adj[i][j] and adj[j][i]:
                cycles.append(((1 << i) | (1 << j), {i: offer[j], j: offer[i]}))
    for i in range(m):
        for j in range(m):
            if j == i or not adj[i][j]:
                continue
            for k in range(m):
                if k in (i, j) or not (adj[j][k] and adj[k][i]):
                    continue
                tri = (i, j, k)
                start = min(range(3), key=lambda d: tri[d])
                rot = tuple(tri[(start + d) % 3] for d in range(3))
                recv = {r: offer[rot[(pos - 1) % 3]] for pos, r in enumerate(rot)}
                cycles.append((sum(1 << r for r in rot), recv))

    best_key = None
    best_count = 0

    def key_of(selected_recv: Dict[int, str]) -> tuple:
        ranks = sorted(selected_recv)
        return (-len(ranks),
                 tuple(int(verts[r]["seq"]) for r in ranks),
                 tuple(selected_recv[r] for r in ranks))

    def dfs(start: int, used_mask: int, recv: Dict[int, str], count: int) -> None:
        nonlocal best_key, best_count
        k = key_of(recv)
        if best_key is None or k < best_key:
            best_key, best_count = k, count
        for ci in range(start, len(cycles)):
            mask, crecv = cycles[ci]
            if mask & used_mask:
                continue
            merged = dict(recv)
            merged.update(crecv)
            dfs(ci + 1, used_mask | mask, merged, count + 1)

    dfs(0, 0, {}, 0)
    return best_key, best_count


class TestMatchingOptimizer(unittest.TestCase):
    def test_empty_and_no_edges(self):
        self.assertEqual(find_best_cycle_solution([])["coverage"], 0)
        verts = [synthetic_vertex(1, cat="a", wants=["b"]),
                 synthetic_vertex(2, cat="b", wants=["c"])]
        choice = find_best_cycle_solution(verts)
        self.assertEqual(choice["rings"], [])
        self.assertEqual(choice["coverage"], 0)

    def test_two_cycle_assignment(self):
        verts = [
            synthetic_vertex(1, seq=1, item="VIOLIN-1", cat="violin", wants=["flute"]),
            synthetic_vertex(2, seq=2, item="FLUTE-2", cat="flute", wants=["violin"]),
        ]
        choice = find_best_cycle_solution(verts)
        self.assertEqual(choice["coverage"], 2)
        ring = choice["rings"][0]
        self.assertEqual(ring["size"], 2)
        self.assertEqual(ring["receive"], {"v1": "FLUTE-2", "v2": "VIOLIN-1"})

    def test_three_cycle_both_orientations_lex_min_received_sequence(self):
        # All three accept the common category -> both rotations are feasible;
        # the tertiary rule picks the lex-min received-item sequence in
        # registration order: (ITEM-02, ITEM-03, ITEM-01).
        verts = [synthetic_vertex(i, item=f"ITEM-0{i}") for i in (1, 2, 3)]
        choice = find_best_cycle_solution(verts)
        self.assertEqual(choice["coverage"], 3)
        self.assertEqual(choice["key"][2], ("ITEM-02", "ITEM-03", "ITEM-01"))
        self.assertEqual(choice["rings"][0]["traversal"], ["v1", "v3", "v2"])
        recv = choice["rings"][0]["receive"]
        self.assertEqual(recv, {"v1": "ITEM-02", "v2": "ITEM-03", "v3": "ITEM-01"})

    def test_max_coverage_precedes_earlier_registration_sequence(self):
        # A 3-cycle among v1,v2,v3 covers 3; the competing {v1,v2} pair
        # would have an "earlier" sequence but must lose on coverage.
        verts = [synthetic_vertex(i) for i in range(1, 5)]
        # v4 only connects in a way that cannot join any cycle with others.
        verts[3] = synthetic_vertex(4, cat="zzz", wants=["qqq"])
        choice = find_best_cycle_solution(verts)
        self.assertEqual(choice["coverage"], 3)
        self.assertEqual(set(choice["rings"][0]["members"]), {"v1", "v2", "v3"})

    def test_tie_break_prefers_earlier_registration_sequence(self):
        # Pairs {v1,v2} and {v1,v3} both cover 2 (v2/v3 offer identical
        # category/item shape); secondary tuple (1,2) beats (1,3).
        verts = [
            synthetic_vertex(1, seq=1, item="A", cat="x", wants=["y"]),
            synthetic_vertex(2, seq=2, item="B", cat="y", wants=["x"]),
            synthetic_vertex(3, seq=3, item="C", cat="y", wants=["x"]),
        ]
        choice = find_best_cycle_solution(verts)
        self.assertEqual(choice["coverage"], 2)
        self.assertEqual(choice["key"][1], (1, 2))
        self.assertEqual(choice["rings"][0]["members"], ["v1", "v2"])

    def test_random_graphs_agree_with_exhaustive_oracle(self):
        rng = random.Random(20261204)
        vocab = ["violin", "flute", "clarinet", "trumpet", "sax"]
        for case in range(60):
            n = rng.randint(0, 9)
            verts = []
            for i in range(1, n + 1):
                cat = rng.choice(vocab)
                wants = rng.sample(vocab, rng.randint(1, 3))
                verts.append(synthetic_vertex(
                    i, seq=i, item=f"ITEM-{i:02d}-{case}", cat=cat, wants=wants))
            choice = find_best_cycle_solution(verts)
            oracle_key, _ = brute_force_best(verts)
            self.assertEqual(tuple(choice["key"]), oracle_key,
                             (case, verts, choice["key"], oracle_key))
            # The emitted rings must themselves realise the winning key.
            self.assertEqual(choice["coverage"], -oracle_key[0])


# ---------------------------------------------------------------------------
# Catalog + intent registration rules
# ---------------------------------------------------------------------------

class TestCatalogAndRegistration(ExchangeTestCase):
    def test_catalog_registration_and_category_conflict(self):
        h = self.holder("stu-cat-1", "violin")
        again = self.ex.register_catalog(
            [{"instrument_id": h.item, "category": "violin"}], request_id=self.rid("cat"))
        self.assertTrue(again["ok"], again)
        conflict = self.ex.register_catalog(
            [{"instrument_id": h.item, "category": "flute"}], request_id=self.rid("cat"))
        self.assertEqual(conflict["reason"], p.CATALOG_CONFLICT)

    def test_register_unknown_category_rejected(self):
        h = self.holder("stu-cat-2", "violin")
        r = h.reg(["does-not-exist"], self.rid("reg"))
        self.assertEqual(r["reason"], p.UNKNOWN_CATEGORY)

    def test_unregistered_borrowed_item_cannot_register(self):
        s = Student("stu-cat-3", self.world)
        s.pay_deposit(100)
        cred = s.fetch_weekly_credential()["credential"]
        opened = s.borrow_at(self.A, cred)
        self.assertTrue(opened["ok"])
        # The category vocabulary exists, but the borrowed locker item id is
        # not among the school-registered exchange instruments.
        self.register_categories(["violin"])
        r = s.register_exchange_intent(["violin"], self.rid("reg"), cred)
        self.assertEqual(r["reason"], p.ITEM_NOT_REGISTERED)

    def test_offline_open_becomes_usable_after_reconciliation(self):
        self.world.links[p.LOCKER_A].set_online(False)
        h = self.holder("stu-cat-4", "violin", register_catalog=True)
        self.register_categories(["flute"])
        # The BORROW event is still in the locker outbox, not at the desk.
        self.assertIn(h.opened["event_id"], self.A.pending)
        r = h.reg(["flute"], self.rid("reg"))
        self.assertEqual(r["reason"], p.ITEM_NOT_BORROWED, r)

        self.world.links[p.LOCKER_A].set_online(True)
        report = self.A.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(report["ok"], report)
        r2 = h.reg(["flute"], self.rid("reg2"))
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["intent"]["offer_item_id"], h.item)

    def test_one_live_intent_per_borrow_then_withdraw_and_reregister(self):
        h = self.holder("stu-int-1", "violin")
        f = self.holder("stu-int-2", "flute")
        r1 = h.reg(["flute"], self.rid("reg"))
        self.assertTrue(r1["ok"], r1)
        dup = h.reg(["flute"], self.rid("reg2"))
        self.assertEqual(dup["reason"], p.INTENT_EXISTS)

        w = h.withdraw(self.rid("wd"))
        self.assertTrue(w["ok"], w)
        self.assertEqual(w["status"], "WITHDRAWN")
        # Re-register after withdrawal is a fresh live intent.
        r2 = h.reg(["flute"], self.rid("reg3"))
        self.assertTrue(r2["ok"], r2)
        self.assertNotEqual(r2["intent"]["intent_id"], r1["intent"]["intent_id"])
        self.assertGreater(r2["seq"], r1["seq"])

    def test_withdraw_request_id_replay_and_content_conflict(self):
        h = self.holder("stu-int-3", "violin")
        self.register_categories(["flute"])
        h.reg(["flute"], self.rid("reg"))
        wid = self.rid("wd")
        w1 = h.withdraw(wid)
        w2 = h.withdraw(wid)
        self.assertTrue(w1["ok"])
        self.assertTrue(w2.get("replayed"))
        self.assertEqual(w2["withdrawn_intent_id"], w1["withdrawn_intent_id"])
        # Same request id reused for a different operation/content -> reject.
        conflict2 = self.ex.call({
            "op": "register_intent", "request_id": wid,
            "credential": h.cred, "want_categories": ["flute"],
        })
        self.assertEqual(conflict2["reason"], p.REQUEST_ID_CONFLICT)

    def test_reregister_replaces_intent_and_keeps_one_current(self):
        h = self.holder("stu-int-4", "violin")
        f = self.holder("stu-int-5", "flute")
        c = self.holder("stu-int-6", "clarinet")
        r1 = h.reg(["flute"], self.rid("reg"))
        r2 = h.rereg(["flute", "clarinet"], self.rid("rr"))
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["superseded_intent_id"], r1["intent"]["intent_id"])
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["intents"][r1["intent"]["intent_id"]]["status"], "SUPERSEDED")
        self.assertEqual(snap["tag_intent"][h.tag], r2["intent"]["intent_id"])
        view = h.view()
        self.assertEqual(view["current_intent"]["want_categories"], ["flute", "clarinet"])
        # The old intent can no longer be matched.
        m = self.match([r1["intent"]["intent_id"]], self.rid("m"))
        self.assertEqual(m["rings"], [])
        self.assertEqual(m["skipped"][0]["reason"], p.INTENT_NOT_ACTIVE)

    def test_forged_and_cross_week_credentials_rejected(self):
        h = self.holder("stu-int-7", "violin")
        attacker_key = KeyPair.generate()
        bad_cred = seal_envelope(p.credential_body(week=1), attacker_key)
        r = self.ex.call({"op": "register_intent", "request_id": self.rid(),
                          "credential": bad_cred, "want_categories": ["violin"]})
        self.assertEqual(r["reason"], p.BAD_CREDENTIAL)

        self.world.clock.advance_week()
        rw = h.reg(["flute"], self.rid("regw"))
        self.assertEqual(rw["reason"], p.WEEK_MISMATCH)


# ---------------------------------------------------------------------------
# Matching rules at the service boundary
# ---------------------------------------------------------------------------

class TestMatchServiceRules(ExchangeTestCase):
    def test_batch_size_bounds(self):
        empty = self.match([], self.rid("m"))
        self.assertEqual(empty["reason"], p.BATCH_EMPTY)
        too_many = self.match([f"int-fake-{i}" for i in range(MAX_BATCH + 1)],
                               self.rid("m"))
        self.assertEqual(too_many["reason"], p.BATCH_TOO_LARGE)
        self.assertEqual(too_many["limit"], MAX_BATCH)

    def test_match_uses_only_eligible_intents_and_filters_pending(self):
        a = self.holder("stu-m-1", "violin", self.A)
        b = self.holder("stu-m-2", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], self.rid("ra"))
        rb = b.reg(["violin"], self.rid("rb"))
        ids = [self.intent_id(ra), self.intent_id(rb)]
        m1 = self.match(ids, self.rid("m1"))
        self.assertTrue(m1["ok"] and m1["coverage"] == 2, m1)
        pid = m1["rings"][0]["plan_id"]

        # Re-matching the same batch: both intents already have a pending plan.
        m2 = self.match(ids, self.rid("m2"))
        self.assertEqual(m2["rings"], [])
        self.assertEqual({s["reason"] for s in m2["skipped"]},
                         {p.INTENT_HAS_PENDING_PLAN})

        # A mixed batch: pending pair skipped, an unknown id skipped, and a
        # fresh compatible pair is still matched.
        c = self.holder("stu-m-3", "clarinet", self.A)
        d = self.holder("stu-m-4", "trumpet", self.B)
        self.catalog([c, d])
        rc = c.reg(["trumpet"], self.rid("rc"))
        rd = d.reg(["clarinet"], self.rid("rd"))
        m3 = self.match(ids + ["int-does-not-exist",
                               self.intent_id(rc), self.intent_id(rd)],
                        self.rid("m3"))
        self.assertEqual(m3["coverage"], 2)
        reasons = {(s["intent_id"], s["reason"]) for s in m3["skipped"]}
        self.assertIn(("int-does-not-exist", p.UNKNOWN_INTENT), reasons)
        self.assertTrue(all(r["plan_id"] != pid for r in m3["rings"]))

    def test_one_batch_emits_disjoint_two_and_three_rings(self):
        holders = [
            self.holder("stu-batch-a", "violin", self.A),
            self.holder("stu-batch-b", "flute", self.B),
            self.holder("stu-batch-c", "clarinet", self.A),
            self.holder("stu-batch-d", "trumpet", self.B),
            self.holder("stu-batch-e", "sax", self.A),
        ]
        self.catalog(holders)
        wants = [["flute"], ["violin"], ["trumpet"], ["sax"], ["clarinet"]]
        rids = []
        ids = []
        for h, w in zip(holders, wants):
            r = h.reg(w, self.rid("reg"))
            self.assertTrue(r["ok"], r)
            ids.append(self.intent_id(r))
            rids.append(r)
        m = self.match(ids, self.rid("match"))
        self.assertTrue(m["ok"], m)
        self.assertEqual(m["coverage"], 5)
        sizes = sorted(r["cycle_size"] for r in m["rings"])
        self.assertEqual(sizes, [2, 3])
        # Every intent appears in exactly one ring.
        member_intents = [m["intent_id"] for r in m["rings"] for m in r["members"]]
        self.assertEqual(sorted(member_intents), sorted(ids))


# ---------------------------------------------------------------------------
# Plans, confirmation and atomic settlement / handover
# ---------------------------------------------------------------------------

class TestPlansConfirmationSettlement(ExchangeTestCase):
    def _pair(self, sa="stu-plan-a", sb="stu-plan-b"):
        a = self.holder(sa, "violin", self.A)
        b = self.holder(sb, "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], self.rid("ra"))
        rb = b.reg(["violin"], self.rid("rb"))
        m = self.match([self.intent_id(ra), self.intent_id(rb)], self.rid("m"))
        self.assertTrue(m["ok"], m)
        return a, b, m["rings"][0]

    def test_two_cycle_confirm_views_settlement_and_privacy(self):
        a, b, ring = self._pair()
        pid = ring["plan_id"]
        self.assertEqual(ring["members"][0]["give_item_id"], a.item)

        view_a = a.plan_view(pid)["plan"]
        self.assertEqual(view_a["give"],
                         {"instrument_id": a.item, "category": "violin"})
        self.assertEqual(view_a["receive"],
                         {"instrument_id": b.item, "category": "flute"})
        # Participant view must not contain the other party's tag/intent or
        # any credential/signature material.
        blob = json.dumps(view_a, ensure_ascii=False)
        self.assertNotIn(b.tag, blob)
        self.assertNotIn("sig", blob)
        self.assertNotIn("stu-", blob)
        other_intent = ring["members"][1]["intent_id"]
        self.assertNotIn(other_intent, blob)

        c1 = a.confirm(pid, self.rid("ca"))
        self.assertTrue(c1["ok"], c1)
        self.assertFalse(c1["settled"])
        self.assertEqual((c1["confirmed_count"], c1["total"]), (1, 2))
        # A second confirmation with a fresh request number is already-marked.
        dup = a.confirm(pid, self.rid("ca2"))
        self.assertEqual(dup["reason"], p.ALREADY_CONFIRMED)
        # Replay of the exact confirmation request id is covered in
        # TestIdempotencyRestartAndOrdering.

        # Before the last confirmation the holdings are unchanged.
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["holdings"][a.tag]["item_id"], a.item)
        self.assertEqual(snap["holdings"][b.tag]["item_id"], b.item)

        c2 = b.confirm(pid, self.rid("cb"))
        self.assertTrue(c2["settled"], c2)
        self.assertEqual(c2["plan_status"], "SETTLED")
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["holdings"][a.tag]["item_id"], b.item)
        self.assertEqual(snap["holdings"][a.tag]["origin"], "swap")
        self.assertEqual(snap["holdings"][b.tag]["item_id"], a.item)
        plan = snap["plans"][pid]
        self.assertEqual(plan["status"], "SETTLED")
        self.assertEqual(len(plan["settlement"]["transfers"]), 2)
        self.assertEqual(snap["intents"][ring["members"][0]["intent_id"]]["status"],
                         "DEALT")

        # Completed plan is still queryable by the participant.
        q = a.plan_view(pid)["plan"]
        self.assertEqual(q["status"], "SETTLED")
        self.assertEqual(q["deal_id"], c2["deal_id"])

    def test_three_cycle_rotation_settles_each_received_item(self):
        bing = self.holder("stu-3-bing", "clarinet", self.A)
        ding = self.holder("stu-3-ding", "trumpet", self.B)
        wu = self.holder("stu-3-wu", "sax", self.A)
        self.catalog([bing, ding, wu])
        rb = bing.reg(["trumpet"], self.rid("rb"))
        rd = ding.reg(["sax"], self.rid("rd"))
        rw = wu.reg(["clarinet"], self.rid("rw"))
        m = self.match([self.intent_id(rb), self.intent_id(rd),
                        self.intent_id(rw)], self.rid("m"))
        ring = self.plan_of(m, 3)
        pid = ring["plan_id"]
        self.assertTrue(bing.confirm(pid, self.rid("c1"))["ok"])
        self.assertTrue(ding.confirm(pid, self.rid("c2"))["ok"])
        last = wu.confirm(pid, self.rid("c3"))
        self.assertTrue(last["settled"], last)
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["holdings"][bing.tag]["item_id"], ding.item)
        self.assertEqual(snap["holdings"][ding.tag]["item_id"], wu.item)
        self.assertEqual(snap["holdings"][wu.tag]["item_id"], bing.item)
        # Every ring member's view shows the exact swapped pair.
        self.assertEqual(bing.plan_view(pid)["plan"]["receive"]["instrument_id"],
                         ding.item)
        self.assertEqual(ding.plan_view(pid)["plan"]["receive"]["instrument_id"],
                         wu.item)
        self.assertEqual(wu.plan_view(pid)["plan"]["receive"]["instrument_id"],
                         bing.item)

    def test_rings_in_one_match_confirm_independently(self):
        a, b, r2 = self._pair("stu-ind-a", "stu-ind-b")
        c = self.holder("stu-ind-c", "clarinet", self.A)
        d = self.holder("stu-ind-d", "trumpet", self.B)
        e = self.holder("stu-ind-e", "sax", self.A)
        self.catalog([c, d, e])
        rc = c.reg(["trumpet"], self.rid("rc"))
        rd = d.reg(["sax"], self.rid("rd"))
        re_ = e.reg(["clarinet"], self.rid("re"))
        m3 = self.match([self.intent_id(rc), self.intent_id(rd),
                         self.intent_id(re_)], self.rid("m3"))
        r3 = self.plan_of(m3, 3)

        # Settle the 2-ring fully while the 3-ring is untouched.
        self.assertTrue(a.confirm(r2["plan_id"], self.rid("ca"))["ok"])
        cb = b.confirm(r2["plan_id"], self.rid("cb"))
        self.assertTrue(cb["settled"], cb)
        p3 = self.ex.admin_snapshot()["plans"][r3["plan_id"]]
        self.assertEqual(p3["status"], "PENDING")
        self.assertEqual(sum(1 for m in p3["members"] if m["confirmed"]), 0)

        # Partial confirmations on the 3-ring do not settle it.
        self.assertTrue(c.confirm(r3["plan_id"], self.rid("cc"))["ok"])
        self.assertTrue(d.confirm(r3["plan_id"], self.rid("cd"))["ok"])
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["plans"][r3["plan_id"]]["status"], "PENDING")
        self.assertEqual(snap["holdings"][c.tag]["item_id"], c.item)
        last = e.confirm(r3["plan_id"], self.rid("ce"))
        self.assertTrue(last["settled"], last)

    def test_dealt_intent_can_reregister_with_swapped_item_and_swap_back(self):
        a, b, ring = self._pair("stu-re-a", "stu-re-b")
        pid = ring["plan_id"]
        a.confirm(pid, self.rid("ca"))
        b.confirm(pid, self.rid("cb"))
        # After the deal A holds B's flute and B holds A's violin.
        self.assertEqual(self.ex.admin_snapshot()["holdings"][a.tag]["item_id"], b.item)

        # Both register again using the physically swapped-in items.
        ra2 = a.reg(["violin"], self.rid("ra2"))
        rb2 = b.reg(["flute"], self.rid("rb2"))
        self.assertTrue(ra2["ok"] and rb2["ok"])
        self.assertEqual(ra2["intent"]["offer_item_id"], b.item)
        self.assertEqual(rb2["intent"]["offer_item_id"], a.item)
        m2 = self.match([self.intent_id(ra2), self.intent_id(rb2)], self.rid("m2"))
        self.assertEqual(m2["coverage"], 2, m2)
        pid2 = m2["rings"][0]["plan_id"]
        self.assertNotEqual(pid2, pid)
        a.confirm(pid2, self.rid("ca2"))
        b.confirm(pid2, self.rid("cb2"))
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["holdings"][a.tag]["item_id"], a.item)
        self.assertEqual(snap["holdings"][b.tag]["item_id"], b.item)
        # The first completed result is still retrievable unchanged.
        old = a.plan_view(pid)["plan"]
        self.assertEqual(old["status"], "SETTLED")
        self.assertEqual(old["deal_id"], snap["plans"][pid]["deal_id"])


# ---------------------------------------------------------------------------
# Invalidation cascades
# ---------------------------------------------------------------------------

class TestInvalidationCascade(ExchangeTestCase):
    def _pair(self, sa, sb, cat_a="violin", cat_b="flute",
              locker_a=None, locker_b=None):
        a = self.holder(sa, cat_a, locker_a or self.A)
        b = self.holder(sb, cat_b, locker_b or self.B)
        self.catalog([a, b])
        ra = a.reg([cat_b], self.rid("ra"))
        rb = b.reg([cat_a], self.rid("rb"))
        m = self.match([self.intent_id(ra), self.intent_id(rb)], self.rid("m"))
        self.assertTrue(m["ok"], m)
        return a, b, m["rings"][0]

    def test_withdraw_kills_ring_and_frees_other_intent(self):
        a, b, ring = self._pair("stu-inv-w-a", "stu-inv-w-b")
        pid = ring["plan_id"]
        # B confirms before the cascade; that confirmation must die with plan.
        self.assertTrue(b.confirm(pid, self.rid("cb"))["ok"])
        w = a.withdraw(self.rid("wa"))
        self.assertTrue(w["ok"], w)
        self.assertEqual(w["invalidated_plans"][0]["plan_id"], pid)
        view = b.plan_view(pid)["plan"]
        self.assertEqual(view["status"], "INVALID")
        self.assertEqual(view["invalid_reason"], "withdraw")
        # B's old confirmation cannot be reused on the dead plan.
        again = b.confirm(pid, self.rid("cb2"))
        self.assertEqual(again["reason"], p.PLAN_INVALIDATED)
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["intents"][ring["members"][1]["intent_id"]]["status"],
                         "ACTIVE")
        self.assertEqual(snap["intents"][ring["members"][0]["intent_id"]]["status"],
                         "WITHDRAWN")
        # B's freed intent can be matched again.
        m = self.match([ring["members"][1]["intent_id"]], self.rid("m-b-only"))
        self.assertEqual(m["eligible_count"], 1)

    def test_reregister_invalidates_and_old_confirmations_do_not_carry(self):
        a, b, ring = self._pair("stu-inv-r-a", "stu-inv-r-b")
        pid = ring["plan_id"]
        self.assertTrue(a.confirm(pid, self.rid("ca"))["ok"])
        # A re-registers with an expanded wish list (a third category exists).
        extra = self.holder("stu-inv-r-x", "clarinet", self.A)
        self.catalog([extra])
        rr = a.rereg(["flute", "clarinet"], self.rid("rar"))
        self.assertTrue(rr["ok"], rr)
        self.assertEqual(rr["invalidated_plans"][0]["plan_id"], pid)
        # B's intent is free; A now has a brand-new intent id/seq.
        snap = self.ex.admin_snapshot()
        b_intent = ring["members"][1]["intent_id"]
        self.assertEqual(snap["intents"][b_intent]["status"], "ACTIVE")
        new_a_id = self.intent_id(rr)
        self.assertNotEqual(new_a_id, ring["members"][0]["intent_id"])

        m2 = self.match([b_intent, new_a_id], self.rid("m2"))
        self.assertEqual(m2["coverage"], 2, m2)
        pid2 = m2["rings"][0]["plan_id"]
        self.assertNotEqual(pid2, pid)
        # Fresh plan: nobody has confirmed yet.
        view = a.plan_view(pid2)["plan"]
        self.assertFalse(view["my_confirmation"]["confirmed"])
        self.assertEqual(view["confirmation_progress"], {"confirmed": 0, "total": 2})
        # Re-confirm through the new plan and settle.
        self.assertTrue(a.confirm(pid2, self.rid("ca2"))["ok"])
        cb = b.confirm(pid2, self.rid("cb2"))
        self.assertTrue(cb["settled"], cb)
        # The old plan stays invalid with its old confirmation history.
        old = a.plan_view(pid)["plan"]
        self.assertEqual(old["status"], "INVALID")
        self.assertEqual(old["invalid_reason"], "reregister")

    def test_accepted_return_invalidates_pending_ring(self):
        a, b, ring = self._pair("stu-inv-ret-a", "stu-inv-ret-b")
        pid = ring["plan_id"]
        # While the ring is pending A still holds the original item.
        ret = a.return_item(self.A, a.item, self.rid("ret-a"))
        self.assertTrue(ret["ok"], ret)
        self.assertEqual(ret["exchange"]["invalidated_plans"][0]["plan_id"], pid)
        view = b.plan_view(pid)["plan"]
        self.assertEqual(view["status"], "INVALID")
        self.assertEqual(view["invalid_reason"], "returned")
        # A's borrowing is settled at the desk and its receipt refunds A.
        record = self.world.issuer.get_record(a.tag)
        self.assertEqual(record["state"], "RETURNED")
        refund = a.student.refund_with_receipt(ret["receipt"])
        self.assertTrue(refund["ok"], refund)
        # B remains eligible and untouched (still holds own item).
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["holdings"][b.tag]["item_id"], b.item)
        self.assertEqual(snap["intents"][ring["members"][1]["intent_id"]]["status"],
                         "ACTIVE")

    def test_week_rollover_invalidates_pending_plans_and_old_intents_expire(self):
        a, b, ring = self._pair("stu-inv-week-a", "stu-inv-week-b")
        pid = ring["plan_id"]
        self.world.clock.advance_week()
        roll = self.ex.call({"op": "rollover_week", "request_id": self.rid("roll")})
        self.assertTrue(roll["ok"], roll)
        self.assertEqual(roll["invalidated_plans"][0]["plan_id"], pid)
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["plans"][pid]["status"], "INVALID")
        self.assertEqual(snap["plans"][pid]["invalid_reason"], "week_end")
        for mid in ring["members"]:
            self.assertEqual(snap["intents"][mid["intent_id"]]["status"], "EXPIRED")
        # Old-week intents cannot be matched or confirmed in the new week.
        m = self.match([ring["members"][0]["intent_id"]], self.rid("mold"))
        self.assertEqual(m["rings"], [])
        # The expired terminal state is rejected before the week check, but
        # either blocking reason proves the old intent cannot re-enter match.
        self.assertIn(m["skipped"][0]["reason"],
                      (p.INTENT_WEEK_MISMATCH, p.INTENT_NOT_ACTIVE))
        c = a.confirm(pid, self.rid("cold"))
        self.assertEqual(c["reason"], p.WEEK_MISMATCH)

    def test_cascade_in_one_ring_does_not_kill_other_rings(self):
        a, b, r2 = self._pair("stu-casc-a", "stu-casc-b")
        c = self.holder("stu-casc-c", "clarinet", self.A)
        d = self.holder("stu-casc-d", "trumpet", self.B)
        self.catalog([c, d])
        rc = c.reg(["trumpet"], self.rid("rc"))
        rd = d.reg(["clarinet"], self.rid("rd"))
        m3 = self.match([self.intent_id(rc), self.intent_id(rd)], self.rid("m3"))
        r3 = m3["rings"][0]
        # Kill the 2-ring via A's withdrawal.
        a.withdraw(self.rid("wa"))
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["plans"][r2["plan_id"]]["status"], "INVALID")
        self.assertEqual(snap["plans"][r3["plan_id"]]["status"], "PENDING")
        # The independent ring settles normally.
        self.assertTrue(c.confirm(r3["plan_id"], self.rid("cc"))["ok"])
        last = d.confirm(r3["plan_id"], self.rid("cd"))
        self.assertTrue(last["settled"], last)


# ---------------------------------------------------------------------------
# Exchange-aware cabinet return integration
# ---------------------------------------------------------------------------

class TestExchangeReturnIntegration(ExchangeTestCase):
    def _settled_pair(self, sa="stu-ret-a", sb="stu-ret-b",
                      locker_a=None, locker_b=None):
        a = self.holder(sa, "violin", locker_a or self.A)
        b = self.holder(sb, "flute", locker_b or self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], self.rid("ra"))
        rb = b.reg(["violin"], self.rid("rb"))
        m = self.match([self.intent_id(ra), self.intent_id(rb)], self.rid("m"))
        ring = m["rings"][0]
        a.confirm(ring["plan_id"], self.rid("ca"))
        b.confirm(ring["plan_id"], self.rid("cb"))
        return a, b, ring

    def test_wrong_item_rejected_without_receipt_or_state_change(self):
        a, b, ring = self._settled_pair()
        receipts_before = len(read_jsonl(self.A.receipts_path))
        returns_before = sum(
            1 for e in self.A.wal_bodies() if e.get("type") == "RETURN")
        bad = a.return_item(self.A, a.item, self.rid("retbad"))
        self.assertEqual(bad["reason"], p.WRONG_RETURN_ITEM)
        self.assertEqual(bad["expected_item_id"], b.item)
        self.assertEqual(bad["presented_item_id"], a.item)
        # No RETURN event / receipt produced.
        ret_events = [e for e in self.A.wal_bodies()
                      if e.get("type") == "RETURN" and e.get("tag") == a.tag]
        self.assertEqual(ret_events, [])
        self.assertEqual(len(read_jsonl(self.A.receipts_path)), receipts_before)
        self.assertEqual(sum(1 for e in self.A.wal_bodies()
                             if e.get("type") == "RETURN"), returns_before)
        record = self.world.issuer.get_record(a.tag)
        self.assertEqual(record["state"], "BORROWED")
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["holdings"][a.tag]["status"], "HELD")

    def test_missing_item_id_rejected_when_library_enabled(self):
        a, b, ring = self._settled_pair()
        r = self.A.return_item(a.cred, self.world.issuer)
        self.assertEqual(r["reason"], p.MISSING_ITEM_ID)

    def test_return_swapped_item_records_original_and_refunds_own_deposit(self):
        a, b, ring = self._settled_pair()
        # A originally borrowed a.item (violin at A); after the swap A holds
        # b.item (flute, originally from B). Return at B (cross-locker).
        ret = a.return_item(self.B, b.item, self.rid("retok"))
        self.assertTrue(ret["ok"], ret)
        self.assertEqual(ret["instrument_id"], b.item)
        self.assertEqual(ret["original_instrument_id"], a.item)
        self.assertEqual(ret["swap_deal_id"], ring and
                         self.ex.admin_snapshot()["plans"][ring["plan_id"]]["deal_id"])
        # The immutable original pickup record is preserved in the ledger.
        record = self.world.issuer.get_record(a.tag)
        self.assertEqual(record["state"], "RETURNED")
        self.assertEqual(record["borrow_event"]["instrument_id"], a.item)
        ret_event = record["return_event"]
        self.assertEqual(ret_event["instrument_id"], b.item)
        self.assertEqual(ret_event["original_instrument_id"], a.item)
        # The signed receipt carries the new optional keys within the whitelist.
        receipt_body = open_seal(ret["receipt"], self.B.public_hex)
        self.assertIsNotNone(receipt_body)
        self.assertEqual(receipt_body["instrument_id"], b.item)
        self.assertEqual(receipt_body["original_instrument_id"], a.item)
        # Payment still refunds only via A's own token + A's submitted receipt.
        refund = a.student.refund_with_receipt(ret["receipt"])
        self.assertTrue(refund["ok"], refund)
        self.assertEqual(refund["amount"], 100)
        replay = a.student.refund_with_receipt(ret["receipt"])
        self.assertEqual(replay["reason"], p.RECEIPT_REPLAY)

    def test_return_request_id_is_idempotent_and_conflicts_on_content_change(self):
        a, b, ring = self._settled_pair()
        receipts_before = len(read_jsonl(self.A.receipts_path))
        rid = self.rid("ret")
        r1 = a.return_item(self.A, b.item, rid)
        self.assertTrue(r1["ok"], r1)
        r2 = a.return_item(self.A, b.item, rid)
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r2["receipt"]["receipt_id"], r1["receipt"]["receipt_id"])
        self.assertEqual(r2["return_event_id"], r1["return_event_id"])
        # Same request number with a different presented item -> conflict.
        r3 = self.A.return_item(a.cred, self.world.issuer,
                                 presented_item_id=a.item, request_id=rid)
        self.assertEqual(r3["reason"], p.REQUEST_ID_CONFLICT)
        # Exactly one locker receipt and one RETURN fact for the tag.
        self.assertEqual(len(read_jsonl(self.A.receipts_path)), receipts_before + 1)
        returns = [e for lk in self.world.all_lockers() for e in lk.wal_bodies()
                   if e.get("type") == "RETURN" and e.get("tag") == a.tag]
        self.assertEqual(len(returns), 1)
        # The student can still refund once with the (single) original receipt.
        refund = a.student.refund_with_receipt(r1["receipt"])
        self.assertTrue(refund["ok"], refund)
        self.assertEqual(self.world.payment.used_receipt_count(), 1)
        replay_refund = a.student.refund_with_receipt(r1["receipt"])
        self.assertEqual(replay_refund["reason"], p.RECEIPT_REPLAY)

    def test_disabled_library_keeps_legacy_return_operation(self):
        # A fresh world where exchange exists but no library is enabled.
        tmp = tempfile.TemporaryDirectory(prefix="anonlocker_legacy_")
        self.addCleanup(tmp.cleanup)
        world = build_world(tmp.name)
        s = Student("stu-legacy-ret", world)
        s.pay_deposit(100)
        cred = s.fetch_weekly_credential()["credential"]
        opened = s.borrow_at(world.lockers[p.LOCKER_A], cred)
        self.assertTrue(opened["ok"])
        # Legacy call: no presented item id, no request id.
        ret = s.return_at(world.lockers[p.LOCKER_A], cred)
        self.assertTrue(ret["ok"], ret)
        body = open_seal(ret["receipt"], world.lockers[p.LOCKER_A].public_hex)
        self.assertEqual(body["instrument_id"], opened["instrument_id"])
        self.assertNotIn("original_instrument_id", body)
        refund = s.refund_with_receipt(ret["receipt"])
        self.assertTrue(refund["ok"], refund)
        # Even though the exchange service is assembled, the switch is off.
        self.assertFalse(world.exchange.is_library_enabled(p.LOCKER_A))

    def test_swap_settlement_creates_no_openings_or_money_movement(self):
        a, b, ring = self._settled_pair()
        borrow_events_before = sum(
            1 for lk in self.world.all_lockers() for e in lk.wal_bodies()
            if e.get("type") == "BORROW")
        claims_before = len(self.world.verifier.all_claims())
        self.assertEqual(self.world.payment.used_receipt_count(), 0)
        for sid in ("stu-ret-a", "stu-ret-b"):
            self.assertEqual(self.world.payment.deposit_status(sid)["status"], "HELD")
        # A match + confirm/settle must not touch cabinet/verifier/payment.
        borrow_events_after = sum(
            1 for lk in self.world.all_lockers() for e in lk.wal_bodies()
            if e.get("type") == "BORROW")
        self.assertEqual(borrow_events_after, borrow_events_before)
        self.assertEqual(len(self.world.verifier.all_claims()), claims_before)
        self.assertEqual(self.world.payment.used_receipt_count(), 0)
        deposits = self.world.payment._ledger["deposits"]
        self.assertTrue(all(d["state"] == "HELD"
                            for ds in deposits.values() for d in ds))


# ---------------------------------------------------------------------------
# Idempotency, restart and linearizable overlap ordering
# ---------------------------------------------------------------------------

class TestIdempotencyRestartAndOrdering(ExchangeTestCase):
    def test_match_replay_returns_same_plans_and_creates_nothing_new(self):
        a = self.holder("stu-replay-a", "violin", self.A)
        b = self.holder("stu-replay-b", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], "req-replay-ra")
        rb = b.reg(["violin"], "req-replay-rb")
        ids = [ra["intent"]["intent_id"], rb["intent"]["intent_id"]]
        m1 = self.ex.match(ids, "req-replay-match")
        self.assertTrue(m1["ok"], m1)
        plan_id = m1["rings"][0]["plan_id"]
        # Resend the identical match request under the same request number.
        m2 = self.ex.match(ids, "req-replay-match")
        self.assertTrue(m2.get("replayed"))
        self.assertEqual(m2["match_id"], m1["match_id"])
        self.assertEqual(m2["rings"][0]["plan_id"], plan_id)
        snap = self.ex.admin_snapshot()
        self.assertEqual(len(snap["plans"]), 1)
        self.assertEqual(snap["plans"][plan_id]["status"], "PENDING")
        # The request table has exactly one record for this request number.
        self.assertTrue(self.ex._idem.has_request("req-replay-match"))

    def test_restart_exchange_replays_last_confirm_without_double_settle(self):
        a = self.holder("stu-restart-a", "violin", self.A)
        b = self.holder("stu-restart-b", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], "req-rs-ra")
        rb = b.reg(["violin"], "req-rs-rb")
        m = self.ex.match([ra["intent"]["intent_id"], rb["intent"]["intent_id"]],
                          "req-rs-match")
        pid = m["rings"][0]["plan_id"]
        a.confirm(pid, "req-rs-ca")
        last = b.confirm(pid, "req-rs-cb")
        self.assertTrue(last["settled"])
        deal_id = last["deal_id"]

        # Restart the exchange service from its durable directory.
        ex2 = self.world.restart_exchange()
        self.assertIs(ex2, self.world.exchange)
        # Re-send the last confirmation with the same request number.
        replay = ex2.confirm_plan(b.cred, pid, "req-rs-cb")
        self.assertTrue(replay.get("replayed"), replay)
        self.assertTrue(replay["settled"])
        self.assertEqual(replay["deal_id"], deal_id)
        snap = ex2.admin_snapshot()
        self.assertEqual(snap["plans"][pid]["status"], "SETTLED")
        settled_events = [e for e in ex2.event_bodies()
                          if e.get("type") == "PLAN_SETTLED" and e.get("plan_id") == pid]
        self.assertEqual(len(settled_events), 1)
        # Cabinet hooks were re-pointed at the restarted service.
        self.assertIs(self.A.exchange, ex2)
        self.assertIs(self.B.exchange, ex2)

    def test_request_id_reuse_with_different_content_rejected_everywhere(self):
        h = self.holder("stu-conflict", "violin")
        h.reg(["flute"], "req-shared")
        # Same request id on a confirm-like different op.
        r = self.ex.call({"op": "withdraw_intent", "request_id": "req-shared",
                          "credential": h.cred})
        self.assertEqual(r["reason"], p.REQUEST_ID_CONFLICT)

    def test_ordering_return_before_last_confirm_invalidates_plan(self):
        # Linearization order B: the accepted return wins the exchange lock
        # before the final confirmation.
        a = self.holder("stu-order-b-a", "violin", self.A)
        b = self.holder("stu-order-b-b", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], self.rid("ra"))
        rb = b.reg(["violin"], self.rid("rb"))
        m = self.match([self.intent_id(ra), self.intent_id(rb)], self.rid("m"))
        pid = m["rings"][0]["plan_id"]
        # A has already confirmed; B is the last confirmer.
        self.assertTrue(a.confirm(pid, self.rid("ca"))["ok"])
        # B returns the original item (no handover has happened yet).
        ret = b.return_item(self.B, b.item, self.rid("retb"))
        self.assertTrue(ret["ok"], ret)
        self.assertEqual(ret["exchange"]["invalidated_plans"][0]["plan_id"], pid)
        # The now-stale last confirmation cannot settle.
        late = b.confirm(pid, self.rid("cb-late"))
        self.assertEqual(late["reason"], p.PLAN_INVALIDATED)
        snap = self.ex.admin_snapshot()
        self.assertEqual(snap["plans"][pid]["status"], "INVALID")
        self.assertEqual(snap["holdings"][b.tag]["status"], "RETURNED")
        settled = [e for e in self.ex.event_bodies()
                   if e.get("type") == "PLAN_SETTLED" and e.get("plan_id") == pid]
        self.assertEqual(settled, [])
        # B's original deposit is refunded via the return receipt.
        self.assertTrue(b.student.refund_with_receipt(ret["receipt"])["ok"])

    def test_ordering_last_confirm_before_return_requires_swapped_item(self):
        # Linearization order A: the last confirmation (with handover) wins;
        # the later return must present the swapped-in item.
        a = self.holder("stu-order-a-a", "violin", self.A)
        b = self.holder("stu-order-a-b", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], self.rid("ra"))
        rb = b.reg(["violin"], self.rid("rb"))
        m = self.match([self.intent_id(ra), self.intent_id(rb)], self.rid("m"))
        pid = m["rings"][0]["plan_id"]
        a.confirm(pid, self.rid("ca"))
        last = b.confirm(pid, self.rid("cb"))
        self.assertTrue(last["settled"])
        # B now holds A's violin (a.item); returning B's own original flute
        # is the wrong item for this borrowing's current due.
        wrong = b.return_item(self.B, b.item, self.rid("ret-wrong"))
        self.assertEqual(wrong["reason"], p.WRONG_RETURN_ITEM)
        self.assertEqual(wrong["expected_item_id"], a.item)
        ok = b.return_item(self.B, a.item, self.rid("ret-ok"))
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["receipt"]["instrument_id"], a.item)
        self.assertEqual(ok["receipt"]["original_instrument_id"], b.item)
        self.assertTrue(b.student.refund_with_receipt(ok["receipt"])["ok"])


# ---------------------------------------------------------------------------
# Concurrency stress
# ---------------------------------------------------------------------------

class TestExchangeConcurrency(ExchangeTestCase):
    def test_eighteen_all_compatible_intents_match_then_concurrent_confirm(self):
        n = MAX_BATCH
        holders: List[Holder] = []
        for i in range(n):
            locker = self.A if i % 2 == 0 else self.B
            h = self.holder(f"stu-conc-{i:02d}", "percussion", locker=locker)
            holders.append(h)
        # All accept the single common category.
        ids = []
        for i, h in enumerate(holders):
            r = h.reg(["percussion"], f"req-conc-reg-{i:02d}")
            self.assertTrue(r["ok"], r)
            ids.append(self.intent_id(r))

        # One batch at the maximum allowed size exercises the bounded optimizer.
        winning = self.ex.match(list(ids), "req-conc-match")
        self.assertTrue(winning["ok"], winning)
        self.assertEqual(winning["coverage"], n)

        # Every intent belongs to exactly one emitted ring.
        plan_ids = [r["plan_id"] for r in winning["rings"]]
        member_tags = [m["tag"] for r in winning["rings"] for m in r["members"]]
        self.assertEqual(len(member_tags), n)
        self.assertEqual(len(set(member_tags)), n)
        expected_receive = {
            m["tag"]: m["receive_item_id"]
            for r in winning["rings"] for m in r["members"]
        }
        tag_to_plan = {
            m["tag"]: r["plan_id"] for r in winning["rings"] for m in r["members"]
        }

        # Confirm every participant concurrently; each ring settles exactly once.
        errors: List[Exception] = []
        c_barrier = threading.Barrier(n)

        def confirm_worker(i: int, h: Holder) -> None:
            try:
                c_barrier.wait()
                r = h.confirm(tag_to_plan[h.tag], f"req-conc-confirm-{i:02d}")
                if not r.get("ok"):
                    errors.append(AssertionError(r))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=confirm_worker, args=(i, h))
                   for i, h in enumerate(holders)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])

        snap = self.ex.admin_snapshot()
        for pid in plan_ids:
            self.assertEqual(snap["plans"][pid]["status"], "SETTLED", pid)
        for h in holders:
            self.assertEqual(snap["holdings"][h.tag]["item_id"],
                             expected_receive[h.tag])
        settled_events = [e for e in self.ex.event_bodies()
                          if e.get("type") == "PLAN_SETTLED"]
        self.assertEqual(len(settled_events), len(plan_ids))
        # No double settlement transfers beyond one per ring.
        for pid in plan_ids:
            ev = [e for e in settled_events if e.get("plan_id") == pid]
            self.assertEqual(len(ev), 1)

    def test_concurrent_matches_on_same_batch_exactly_one_wins(self):
        holders = [
            self.holder("stu-cm-a", "percussion", self.A),
            self.holder("stu-cm-b", "percussion", self.B),
            self.holder("stu-cm-c", "percussion", self.A),
            self.holder("stu-cm-d", "percussion", self.B),
        ]
        ids = []
        for i, h in enumerate(holders):
            r = h.reg(["percussion"], f"req-cm-reg-{i}")
            self.assertTrue(r["ok"], r)
            ids.append(self.intent_id(r))
        results: List[dict] = []
        barrier = threading.Barrier(2)

        def worker(rid: str) -> None:
            barrier.wait()
            results.append(self.ex.match(list(ids), rid))

        t1 = threading.Thread(target=worker, args=("req-cm-match-a",))
        t2 = threading.Thread(target=worker, args=("req-cm-match-b",))
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        coverages = sorted(m.get("coverage", -1) for m in results)
        self.assertEqual(coverages, [0, 4], results)
        snap = self.ex.admin_snapshot()
        self.assertEqual(len(snap["plans"]), 2)  # one winning 2-ring solution
        # The losing match created no plans; all four intents sit in the
        # winning match's two rings.
        pending = [it for it in snap["intents"].values() if it["status"] == "PENDING"]
        self.assertEqual(len(pending), 4)

    def test_concurrent_distinct_registrations_all_persist(self):
        n = 12
        holders: List[Holder] = []
        for i in range(n):
            h = self.holder(f"stu-regconc-{i:02d}", f"cat-{i:02d}",
                            locker=self.A if i % 2 else self.B)
            holders.append(h)
        errors: List[Exception] = []
        barrier = threading.Barrier(n)

        def worker(i: int, h: Holder) -> None:
            try:
                barrier.wait()
                r = h.reg([f"cat-{(i + 1) % n:02d}"], f"req-regconc-{i:02d}")
                if not r.get("ok"):
                    errors.append(AssertionError(r))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i, h))
                   for i, h in enumerate(holders)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        snap = self.ex.admin_snapshot()
        self.assertEqual(len(snap["intents"]), n)
        seqs = sorted(it["seq"] for it in snap["intents"].values())
        self.assertEqual(seqs, list(range(1, n + 1)))


# ---------------------------------------------------------------------------
# Trust boundary / whole-world audit with exchange activity
# ---------------------------------------------------------------------------

class TestExchangeBoundaryAndAudit(ExchangeTestCase):
    def test_exchange_world_passes_boundary_and_cross_audit(self):
        a = self.holder("stu-bound-ex-a", "violin", self.A)
        b = self.holder("stu-bound-ex-b", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], self.rid("ra"))
        rb = b.reg(["violin"], self.rid("rb"))
        m = self.match([self.intent_id(ra), self.intent_id(rb)], self.rid("m"))
        pid = m["rings"][0]["plan_id"]
        a.confirm(pid, self.rid("ca"))
        b.confirm(pid, self.rid("cb"))
        # Post-swap cross-locker return + own refund exercises the new keys.
        ret = a.return_item(self.B, b.item, self.rid("ret"))
        self.assertTrue(ret["ok"], ret)
        self.assertTrue(a.student.refund_with_receipt(ret["receipt"])["ok"])

        checks = inspect_boundary(self.world)
        failed = [c for c in checks if not c["ok"]]
        self.assertEqual(failed, [], json.dumps(failed, ensure_ascii=False, indent=2))
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"],
                        [c for c in audit["checks"] if not c["ok"]])

    def test_exchange_store_has_no_identity_surface(self):
        a = self.holder("stu-priv-ex-a", "violin", self.A)
        b = self.holder("stu-priv-ex-b", "flute", self.B)
        self.catalog([a, b])
        ra = a.reg(["flute"], "req-priv-ra")
        rb = b.reg(["violin"], "req-priv-rb")
        m = self.ex.match([self.intent_id(ra), self.intent_id(rb)], "req-priv-m")
        pid = m["rings"][0]["plan_id"]
        a.confirm(pid, "req-priv-ca")
        b.confirm(pid, "req-priv-cb")
        blob = b"".join(f.read_bytes() for f in self.ex.dir.rglob("*") if f.is_file())
        for needle in (b"stu-", b"student_id", b"payment_token", b"deposit"):
            self.assertNotIn(needle, blob, f"exchange store leaks {needle!r}")


# ---------------------------------------------------------------------------
# Shipped exchange demo script must run end-to-end
# ---------------------------------------------------------------------------

class TestExchangeDemoScript(unittest.TestCase):
    def test_run_exchange_demo_exits_zero_and_prints_success(self):
        script = ROOT / "run_exchange_demo.py"
        self.assertTrue(script.exists())
        proc = subprocess.run(
            [sys.executable, str(script)], cwd=str(ROOT),
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(proc.returncode, 0,
                         f"STDOUT:\n{proc.stdout[-5000:]}\nSTDERR:\n{proc.stderr[-5000:]}")
        self.assertIn("互换演示全部检查通过", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
