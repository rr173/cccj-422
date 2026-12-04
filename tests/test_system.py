"""End-to-end invariant tests for the anonymous instrument locker simulation.

Run with:  python3 run_tests.py
or:        python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import (  # noqa: E402
    inspect_boundary,
    payment_has_no_enumeration_api,
    payment_source_isolated,
)
from anonlocker.codec import seal  # noqa: E402
from anonlocker.ed25519 import (  # noqa: E402
    KeyPair,
    public_key_from_seed,
    sign_message,
    verify_message,
)
from anonlocker.storage import read_jsonl  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.verifier import VerifierError  # noqa: E402
from anonlocker.world import build_world  # noqa: E402


class WorldTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="anonlocker_test_")
        self.world = build_world(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.A = self.world.lockers[p.LOCKER_A]
        self.B = self.world.lockers[p.LOCKER_B]

    def student(self, sid: str, name: str | None = None) -> Student:
        return Student(sid, self.world, name=name)

    def paid_credential(self, sid: str, amount: int = 100):
        """Pay deposit and fetch this week's credential; return (student, cred)."""
        s = self.student(sid)
        pay = s.pay_deposit(amount)
        self.assertTrue(pay["ok"], pay)
        issued = s.fetch_weekly_credential()
        self.assertTrue(issued["ok"], issued)
        return s, issued["credential"]

    def race(self, cred, locker_x, locker_y):
        """Run the same credential at two lockers under a shared barrier."""
        outcomes = []
        barrier = threading.Barrier(2)

        def worker(locker):
            try:
                outcomes.append(locker.borrow(cred, self.world.verifier,
                                              self.world.issuer, barrier=barrier))
            except Exception as exc:  # pragma: no cover - surfaced as failure
                outcomes.append({"ok": False, "exception": repr(exc)})

        threads = [threading.Thread(target=worker, args=(locker_x,)),
                   threading.Thread(target=worker, args=(locker_y,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "race threads hung")
        return outcomes

    def cred_tag(self, cred) -> str:
        from anonlocker.codec import open_seal
        body = open_seal(cred, self.world.issuer_key.public_hex)
        self.assertIsNotNone(body)
        return body["tag"]


# ---------------------------------------------------------------------------
# Crypto layer
# ---------------------------------------------------------------------------

class TestEd25519Vectors(unittest.TestCase):
    RFC1_SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    RFC1_PUB = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    RFC1_SIG = (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901"
        "555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    RFC2_SEED = "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"
    RFC2_PUB = "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
    RFC2_SIG = (
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    )

    def test_rfc8032_test1_exact_vector(self):
        seed = bytes.fromhex(self.RFC1_SEED)
        self.assertEqual(public_key_from_seed(seed).hex(), self.RFC1_PUB)
        sig = sign_message(b"", seed)
        self.assertEqual(sig.hex(), self.RFC1_SIG)
        self.assertTrue(verify_message(b"", sig, bytes.fromhex(self.RFC1_PUB)))

    def test_rfc8032_test2_exact_vector(self):
        seed = bytes.fromhex(self.RFC2_SEED)
        self.assertEqual(public_key_from_seed(seed).hex(), self.RFC2_PUB)
        sig = sign_message(b"r", seed)
        self.assertEqual(sig.hex(), self.RFC2_SIG)
        self.assertTrue(verify_message(b"r", sig, bytes.fromhex(self.RFC2_PUB)))
        self.assertFalse(verify_message(b"s", sig, bytes.fromhex(self.RFC2_PUB)))

    def test_keygen_roundtrip_and_tamper(self):
        kp = KeyPair.generate()
        sig = kp.sign(b"message")
        self.assertEqual(len(kp.seed), 32)
        self.assertEqual(len(kp.public), 32)
        self.assertTrue(kp.verify(b"message", sig))
        self.assertFalse(kp.verify(b"other", sig))
        bad = bytearray(sig)
        bad[10] ^= 0xFF
        self.assertFalse(kp.verify(b"message", bytes(bad)))

    @unittest.skipUnless(shutil.which("openssl"), "openssl not available")
    def test_openssl_interop_both_directions(self):
        tmp = tempfile.mkdtemp(prefix="edssl_")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        kp = KeyPair.generate()
        der = bytes.fromhex("302e020100300506032b657004220420") + kp.seed
        der_path = os.path.join(tmp, "k.der")
        pem_path = os.path.join(tmp, "k.pem")
        pub_path = os.path.join(tmp, "pub.pem")
        msg_path = os.path.join(tmp, "m")
        sig_ossl = os.path.join(tmp, "ossl.sig")
        sig_ours = os.path.join(tmp, "ours.sig")
        Path(der_path).write_bytes(der)
        Path(msg_path).write_bytes(b"interop \xe4\xb8\xad\xe6\x96\x87")
        subprocess.run(["openssl", "pkey", "-inform", "DER", "-in", der_path,
                        "-outform", "PEM", "-out", pem_path], check=True,
                       capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", pem_path, "-pubout",
                        "-out", pub_path], check=True, capture_output=True)
        # OpenSSL signs -> our verifier
        subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", pem_path,
                        "-rawin", "-in", msg_path, "-out", sig_ossl],
                       check=True, capture_output=True)
        self.assertTrue(verify_message(Path(msg_path).read_bytes(),
                                       Path(sig_ossl).read_bytes(), kp.public))
        # Our sign -> OpenSSL verifies
        Path(sig_ours).write_bytes(kp.sign(Path(msg_path).read_bytes()))
        r = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin",
                            "-inkey", pub_path, "-rawin", "-in", msg_path,
                            "-sigfile", sig_ours], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode())


# ---------------------------------------------------------------------------
# Issuance rules
# ---------------------------------------------------------------------------

class TestIssuanceRules(WorldTestCase):
    def test_deposit_required_before_credential(self):
        s = self.student("stu-nodep")
        r = s.fetch_weekly_credential()
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], p.DEPOSIT_NOT_HELD)

    def test_one_credential_per_student_per_week(self):
        s, c1 = self.paid_credential("stu-once")
        self.assertIsNotNone(c1["sig"])
        r2 = s.fetch_weekly_credential()
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], p.ALREADY_ISSUED)
        # A second deposit while the first is held is also rejected.
        self.assertEqual(s.pay_deposit()["reason"], p.DEPOSIT_ALREADY_HELD)

    def test_cancelled_student_cannot_fetch(self):
        s, _ = self.paid_credential("stu-cancelfetch")
        cancel = s.cancel_deposit()
        self.assertTrue(cancel["ok"], cancel)
        r = s.fetch_weekly_credential()
        self.assertEqual(r["reason"], p.STUDENT_CANCELLED)

    def test_forged_and_tampered_credentials_rejected(self):
        s, cred = self.paid_credential("stu-forge")
        attacker = KeyPair.generate()
        forged_body = p.credential_body(week=self.world.clock.week)
        forged = seal(forged_body, attacker)
        r_locker = self.A.borrow(forged, self.world.verifier, self.world.issuer)
        self.assertEqual(r_locker["reason"], p.BAD_CREDENTIAL)

        # Verifier independently rejects a claim wrapping a forged ticket.
        req = seal(p.claim_request_body(p.LOCKER_A, forged,
                                         self.world.clock.now()),
                   self.world.locker_keys[p.LOCKER_A])
        r_verifier = self.world.verifier.claim(req)
        self.assertEqual(r_verifier["reason"], p.BAD_CREDENTIAL)

        # Tamper with a valid signature.
        tampered = json.loads(json.dumps(cred))
        tampered["sig"] = tampered["sig"][:-2] + ("00" if tampered["sig"][-2:] != "00" else "11")
        r_tamper = self.B.borrow(tampered, self.world.verifier, self.world.issuer)
        self.assertEqual(r_tamper["reason"], p.BAD_CREDENTIAL)

    def test_credential_only_valid_for_current_week(self):
        _, cred = self.paid_credential("stu-week")
        self.world.clock.advance_week()
        r = self.A.borrow(cred, self.world.verifier, self.world.issuer)
        self.assertEqual(r["reason"], p.WEEK_MISMATCH)


# ---------------------------------------------------------------------------
# Privacy / unlinkability
# ---------------------------------------------------------------------------

class TestPrivacy(WorldTestCase):
    def test_cross_week_tags_are_independent_and_unlinkable(self):
        s, c1 = self.paid_credential("stu-link")
        r1 = s.borrow_at(self.A, c1)
        self.assertTrue(r1["ok"], r1)
        ret1 = s.return_at(self.A, c1)
        self.assertTrue(ret1["ok"], ret1)
        refund1 = s.refund_with_receipt(ret1["receipt"])
        self.assertTrue(refund1["ok"], refund1)

        self.world.clock.advance_week()
        pay2 = s.pay_deposit()
        self.assertTrue(pay2["ok"], pay2)
        issued2 = s.fetch_weekly_credential()
        self.assertTrue(issued2["ok"], issued2)
        c2 = issued2["credential"]

        body1 = {k: v for k, v in c1.items() if k != "sig"}
        body2 = {k: v for k, v in c2.items() if k != "sig"}
        self.assertNotEqual(body1["tag"], body2["tag"])
        self.assertNotEqual(body1["cred_id"], body2["cred_id"])
        self.assertEqual(body1["week"], 1)
        self.assertEqual(body2["week"], 2)
        # Tags are full 128-bit random hex identifiers (plus type prefix).
        self.assertEqual(len(body1["tag"].removeprefix("tg-")), 32)
        self.assertEqual(len(body2["tag"].removeprefix("tg-")), 32)

        # Adversary view = everything the lockers + verification service hold.
        adversary_view = {
            "locker_wal": {
                lid: [b for b in lk.wal_bodies()]
                for lid, lk in self.world.lockers.items()
            },
            "verifier_claims": self.world.verifier.all_claims(),
            "revocation": {
                "epoch": self.world.verifier.revocation_epoch,
                "tags": self.world.verifier._revocation["revoked_tags"],
            },
        }
        blob = json.dumps(adversary_view, ensure_ascii=False).encode()
        self.assertNotIn(b"stu-link", blob)
        self.assertNotIn(b"student_id", blob)
        # No field in the two weekly claim records can join them.
        t1, t2 = body1["tag"], body2["tag"]
        claim1 = self.world.verifier.get_claim(t1)
        claim2 = self.world.verifier.get_claim(t2)
        self.assertIsNotNone(claim1)
        self.assertIsNone(claim2)  # c2 never presented
        self.assertEqual(set(claim1.keys()),
                         {"claim_id", "tag", "cred_id", "week", "locker_id",
                          "ts", "status", "revocation_epoch"})

    def test_verifier_store_has_no_identity_surface(self):
        self.paid_credential("stu-secret")
        # Drive a borrow + cancellation so every verifier file is populated.
        s, c = self.paid_credential("stu-secret2")
        self.assertTrue(s.borrow_at(self.A, c)["ok"])
        s.cancel_deposit()
        for path in self.world.verifier.dir.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                for needle in (b"stu-", b"student_id", b"payment_token", b"deposit"):
                    self.assertNotIn(needle, data, f"{path} contains {needle!r}")
        self.assertFalse(hasattr(self.world.verifier, "students"))
        for claim in self.world.verifier.all_claims().values():
            self.assertNotIn("student_id", claim)


# ---------------------------------------------------------------------------
# Concurrency / exactly-once opening
# ---------------------------------------------------------------------------

class TestConcurrency(WorldTestCase):
    def test_different_credentials_parallel_on_two_lockers_both_open(self):
        s1, c1 = self.paid_credential("stu-par-a")
        s2, c2 = self.paid_credential("stu-par-b")
        barrier = threading.Barrier(2)
        results = []

        def run(student, cred, locker):
            results.append(student.borrow_at(locker, cred, barrier=barrier))

        t1 = threading.Thread(target=run, args=(s1, c1, self.A))
        t2 = threading.Thread(target=run, args=(s2, c2, self.B))
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertTrue(all(r["ok"] for r in results), results)
        tags = {r["tag"] for r in results}
        self.assertEqual(len(tags), 2)
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]])

    def test_same_credential_race_exactly_one_open(self):
        for i in range(12):
            sid = f"stu-race-{i}"
            _, cred = self.paid_credential(sid)
            outcomes = self.race(cred, self.A, self.B)
            wins = [o for o in outcomes if o.get("ok") and o.get("opened")]
            self.assertEqual(len(wins), 1, (i, outcomes))
            losers = [o for o in outcomes if not o.get("ok")]
            self.assertTrue(any(o.get("reason") == p.DOUBLE_SPEND for o in losers),
                            (i, outcomes))
            tag = wins[0]["tag"]
            # Verifier has exactly one winning claim.
            claims = [c for c in self.world.verifier.all_claims().values()
                       if c["tag"] == tag]
            self.assertEqual(len(claims), 1)
            # Exactly one BORROW WAL fact across both independent lockers.
            wal_borrows = [
                b for lk in self.world.lockers.values() for b in lk.wal_bodies()
                if b.get("type") == "BORROW" and b.get("tag") == tag
            ]
            self.assertEqual(len(wal_borrows), 1)
            # A later sequential presentation is still rejected.
            again = self.B.borrow(cred, self.world.verifier, self.world.issuer)
            self.assertFalse(again["ok"])
            self.assertIn(again["reason"], (p.DOUBLE_SPEND, p.REVOKED))

    def test_many_distinct_credentials_concurrent(self):
        threads = []
        results = []
        barrier = threading.Barrier(6)

        def worker(i, locker):
            s, cred = self.paid_credential(f"stu-many-{i}")
            results.append(s.borrow_at(locker, cred, barrier=barrier))

        for i in range(6):
            locker = self.A if i % 2 == 0 else self.B
            t = threading.Thread(target=worker, args=(i, locker))
            threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(len(results), 6)
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(len({r["tag"] for r in results}), 6)


# ---------------------------------------------------------------------------
# Revocation / cancellation
# ---------------------------------------------------------------------------

class TestRevocation(WorldTestCase):
    def test_cancel_before_use_invalidates_ticket_at_both_lockers(self):
        s, cred = self.paid_credential("stu-rev-unused")
        tag = self.cred_tag(cred)
        cancel = s.cancel_deposit()
        self.assertTrue(cancel["ok"], cancel)
        self.assertTrue(cancel["revocation_published"]["durable"])
        epoch = cancel["epoch"]
        self.assertEqual(self.world.verifier.revocation_epoch, epoch)
        self.assertTrue(self.world.verifier.is_revoked(tag))

        r_a = self.A.borrow(cred, self.world.verifier, self.world.issuer)
        r_b = self.B.borrow(cred, self.world.verifier, self.world.issuer)
        self.assertEqual(r_a["reason"], p.REVOKED, r_a)
        self.assertEqual(r_b["reason"], p.REVOKED, r_b)

        self.assertIsNone(self.world.verifier.get_claim(tag))
        wal = [b for lk in self.world.lockers.values() for b in lk.wal_bodies()
               if b.get("tag") == tag]
        self.assertEqual(wal, [])
        for lk in self.world.lockers.values():
            self.assertFalse(any(slot["tag"] == tag
                                 for slot in lk.cabinet_snapshot()["slots"]))
        # No loan outstanding -> deposit refunded through cancellation.
        self.assertEqual(cancel["payment"]["ok"], True)
        self.assertEqual(cancel["payment"]["refund"]["reason"], "deposit_cancellation")

    def test_cancellation_is_idempotent_and_epoch_monotonic(self):
        s, _ = self.paid_credential("stu-rev-idem")
        c1 = s.cancel_deposit()
        epoch = c1["epoch"]
        c2 = s.cancel_deposit()
        self.assertTrue(c2.get("idempotent"))
        self.assertEqual(self.world.verifier.revocation_epoch, epoch)

    def test_forged_revocation_list_rejected(self):
        attacker = KeyPair.generate()
        body = p.revocation_list_body(epoch=999, tags=["tg-evil"], week=1,
                                      cancellation_id="cancel-x",
                                      issued_at=self.world.clock.now())
        bad_list = seal(body, attacker)
        with self.assertRaises(VerifierError):
            self.world.verifier.publish_revocation_list(bad_list)

        # A stale epoch (lower than current) is also rejected.
        s, _ = self.paid_credential("stu-rev-stale")
        s.cancel_deposit()
        stale = seal(p.revocation_list_body(
            epoch=1, tags=["tg-old"], week=1, cancellation_id="cancel-old",
            issued_at=self.world.clock.now()), self.world.issuer_key)
        with self.assertRaises(VerifierError):
            self.world.verifier.publish_revocation_list(stale)

    def test_revoked_used_credential_keeps_anonymous_pending_record(self):
        s, cred = self.paid_credential("stu-rev-used")
        opened = s.borrow_at(self.A, cred)
        self.assertTrue(opened["ok"], opened)
        tag = opened["tag"]

        cancel = s.cancel_deposit()
        self.assertTrue(cancel["ok"], cancel)
        self.assertIn(tag, cancel["pending_return_tags"])

        # The anonymous record of "borrowed this week, still pending return"
        # survives revocation and is still readable.
        record = self.world.issuer.get_record(tag)
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "BORROWED")
        self.assertEqual(record["week"], 1)
        self.assertEqual(record["borrow_locker"], p.LOCKER_A)
        self.assertIsNotNone(record["borrow_event"]["instrument_id"])

        # Original ticket can no longer open anywhere after cancellation.
        again = self.B.borrow(cred, self.world.verifier, self.world.issuer)
        self.assertEqual(again["reason"], p.REVOKED, again)

        # But returning the already-borrowed instrument still works.  Return
        # processing is driven by the anonymous ledger, not revocation.
        ret = s.return_at(self.B, cred)
        self.assertTrue(ret["ok"], ret)
        record2 = self.world.issuer.get_record(tag)
        self.assertEqual(record2["state"], "RETURNED")
        self.assertEqual(record2["return_locker"], p.LOCKER_B)

        # The B-signed receipt is accepted by Payment and refunds exactly once.
        refund = s.refund_with_receipt(ret["receipt"])
        self.assertTrue(refund["ok"], refund)
        replay = s.refund_with_receipt(ret["receipt"])
        self.assertEqual(replay["reason"], p.RECEIPT_REPLAY)

        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]])


# ---------------------------------------------------------------------------
# Offline window, crash and restart reconciliation
# ---------------------------------------------------------------------------

class TestCrashAndReconcile(WorldTestCase):
    def test_offline_after_open_crash_restart_reconciles(self):
        s, cred = self.paid_credential("stu-crash")
        self.world.links[p.LOCKER_A].set_online(False)

        opened = s.borrow_at(self.A, cred)
        self.assertTrue(opened["ok"], opened)
        event_id = opened["event_id"]
        self.assertEqual(opened["delivery"]["still_pending"], [event_id])

        # Locker A crashes; its in-memory object is discarded.
        self.A.crash()
        A2 = self.world.restart_locker(p.LOCKER_A)
        self.assertIn(event_id, A2.pending)
        self.assertTrue(any(e["event_id"] == event_id for e in A2.wal))

        # Link restored; restarted locker replays the outbox and reconciles.
        self.world.links[p.LOCKER_A].set_online(True)
        report_a = A2.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(report_a["ok"], report_a)
        self.assertIn(event_id, report_a["flush"]["delivered"])

        # Locker B restarts too and completes its own reconciliation.
        B2 = self.world.restart_locker(p.LOCKER_B)
        report_b = B2.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(report_b["ok"], report_b)

        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]])

    def test_both_lockers_restart_after_activity(self):
        s1, c1 = self.paid_credential("stu-restart-a")
        s2, c2 = self.paid_credential("stu-restart-b")
        r1 = s1.borrow_at(self.A, c1)
        r2 = s2.borrow_at(self.B, c2)
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertTrue(s1.return_at(self.A, c1)["ok"])
        self.assertTrue(s2.return_at(self.B, c2)["ok"])

        A2 = self.world.restart_locker(p.LOCKER_A)
        B2 = self.world.restart_locker(p.LOCKER_B)
        ra = A2.reconcile(self.world.issuer, self.world.verifier)
        rb = B2.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(ra["ok"], ra)
        self.assertTrue(rb["ok"], rb)
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]])
        for tag in (r1["tag"], r2["tag"]):
            self.assertEqual(self.world.issuer.get_record(tag)["state"], "RETURNED")

    def test_outbox_replay_is_idempotent(self):
        s, cred = self.paid_credential("stu-idem-event")
        self.world.links[p.LOCKER_B].set_online(False)
        opened = s.borrow_at(self.B, cred)
        event_id = opened["event_id"]
        self.world.links[p.LOCKER_B].set_online(True)

        B2 = self.world.restart_locker(p.LOCKER_B)
        first = B2.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(first["ok"], first)
        second = B2.reconcile(self.world.issuer, self.world.verifier)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["flush"]["delivered"], [])

        events = read_jsonl(self.world.issuer.events_path)
        self.assertEqual(sum(1 for e in events if e["event_id"] == event_id), 1)


# ---------------------------------------------------------------------------
# Payment side
# ---------------------------------------------------------------------------

class TestPaymentBoundaryAndRefund(WorldTestCase):
    def _borrow_and_return(self, sid, locker_borrow=None, locker_return=None):
        s, cred = self.paid_credential(sid)
        lb = locker_borrow or self.A
        lr = locker_return or self.A
        opened = s.borrow_at(lb, cred)
        self.assertTrue(opened["ok"], opened)
        returned = s.return_at(lr, cred)
        self.assertTrue(returned["ok"], returned)
        return s, returned["receipt"]

    def test_receipt_refund_happy_path_and_replay(self):
        s, receipt = self._borrow_and_return("stu-pay-ok")
        result = s.refund_with_receipt(receipt)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["refund"]["amount"], 100)
        self.assertEqual(result["refund"]["reason"], "return_receipt")
        deposits = self.world.payment.payment_records("stu-pay-ok")
        self.assertEqual(deposits[-1]["state"], "REFUNDED")

        replay = s.refund_with_receipt(receipt)
        self.assertEqual(replay["reason"], p.RECEIPT_REPLAY)
        self.assertEqual(self.world.payment.used_receipt_count(), 1)

    def test_forged_receipt_and_bad_token_rejected(self):
        s, receipt = self._borrow_and_return("stu-pay-forge")
        attacker = KeyPair.generate()
        forged = seal(p.return_receipt_body(
            receipt["receipt_id"], p.LOCKER_A, 1, "tg-x", "ev-x",
            "inst-x", self.world.clock.now()), attacker)
        r = s.refund_with_receipt(forged)
        self.assertEqual(r["reason"], p.BAD_RECEIPT)

        r_token = self.world.payment.refund_for_return(
            "stu-pay-forge", "paytok-bogus", receipt)
        self.assertEqual(r_token["reason"], p.BAD_PAYMENT_TOKEN)

    def test_refund_requires_still_held_deposit(self):
        # Alice completes and refunds her cycle.
        s_alice, receipt_alice = self._borrow_and_return("stu-pay-done")
        self.assertTrue(s_alice.refund_with_receipt(receipt_alice)["ok"])
        # Bob has a fresh valid receipt; Alice presenting it with her old
        # (already refunded) token must not refund again.
        s_bob, receipt_bob = self._borrow_and_return("stu-pay-bob")
        r = self.world.payment.refund_for_return(
            "stu-pay-done", s_alice.latest_payment_token(), receipt_bob)
        self.assertEqual(r["reason"], p.DEPOSIT_NOT_HELD)
        # Bob can still refund his own.
        self.assertTrue(s_bob.refund_with_receipt(receipt_bob)["ok"])

    def test_no_overcharge_and_new_cycle_after_refund(self):
        s, receipt = self._borrow_and_return("stu-cycle")
        self.assertTrue(s.refund_with_receipt(receipt)["ok"])
        # A new weekly cycle accepts a new deposit.
        pay2 = s.pay_deposit(100, week=2)
        self.assertTrue(pay2["ok"], pay2)
        deposits = self.world.payment.payment_records("stu-cycle")
        self.assertEqual(len(deposits), 2)
        self.assertEqual(deposits[0]["state"], "REFUNDED")
        self.assertEqual(deposits[1]["state"], "HELD")
        # Duplicate hold while one is active is impossible.
        self.assertEqual(s.pay_deposit()["reason"], p.DEPOSIT_ALREADY_HELD)

    def test_payment_has_no_borrow_enumeration_surface(self):
        s, receipt = self._borrow_and_return("stu-enum")
        self.assertTrue(s.refund_with_receipt(receipt)["ok"])
        ok_api, bad = payment_has_no_enumeration_api()
        self.assertTrue(ok_api, bad)
        ok_src, detail = payment_source_isolated()
        self.assertTrue(ok_src, detail)
        # The Payment object holds no component references.
        from anonlocker.issuer import Issuer
        from anonlocker.locker import Locker
        from anonlocker.verifier import Verifier
        for value in vars(self.world.payment).values():
            self.assertNotIsInstance(value, (Issuer, Verifier, Locker))
        # Its ledger contains only the one receipt the student chose to submit.
        ledger = self.world.payment._ledger
        self.assertEqual(len(ledger["used_receipts"]), 1)
        self.assertFalse(hasattr(self.world.payment, "list_borrows"))
        self.assertFalse(hasattr(self.world.payment, "all_active_tags"))

    def test_clean_cancellation_refunds_without_receipt(self):
        s, _ = self.paid_credential("stu-clean-cancel")
        cancel = s.cancel_deposit()
        self.assertTrue(cancel["ok"])
        self.assertTrue(cancel["payment"]["ok"])
        self.assertEqual(cancel["payment"]["refund"]["reason"],
                         "deposit_cancellation")
        self.assertEqual(self.world.payment.used_receipt_count(), 0)


# ---------------------------------------------------------------------------
# Whole-world trust boundary
# ---------------------------------------------------------------------------

class TestTrustBoundaryInspection(WorldTestCase):
    def test_full_world_passes_boundary_checks(self):
        # Populate every corner: parallel borrows, cross-locker return +
        # receipt refund, clean revocation, and revoked-used pending loan.
        s1, c1 = self.paid_credential("stu-bound-1")
        s2, c2 = self.paid_credential("stu-bound-2")
        self.assertTrue(s1.borrow_at(self.A, c1)["ok"])
        self.assertTrue(s2.borrow_at(self.B, c2)["ok"])
        ret1 = s1.return_at(self.B, c1)  # cross-locker return
        self.assertTrue(ret1["ok"])
        self.assertTrue(s1.refund_with_receipt(ret1["receipt"])["ok"])
        ret2 = s2.return_at(self.A, c2)
        self.assertTrue(ret2["ok"])
        self.assertTrue(s2.refund_with_receipt(ret2["receipt"])["ok"])

        s3, c3 = self.paid_credential("stu-bound-3")
        self.assertTrue(s3.cancel_deposit()["ok"])
        self.assertEqual(self.A.borrow(c3, self.world.verifier,
                                       self.world.issuer)["reason"], p.REVOKED)

        s4, c4 = self.paid_credential("stu-bound-4")
        opened4 = s4.borrow_at(self.A, c4)
        self.assertTrue(opened4["ok"])
        s4.cancel_deposit()
        ret4 = s4.return_at(self.B, c4)
        self.assertTrue(ret4["ok"])
        self.assertTrue(s4.refund_with_receipt(ret4["receipt"])["ok"])

        checks = inspect_boundary(self.world)
        failed = [c for c in checks if not c["ok"]]
        self.assertEqual(failed, [], json.dumps(failed, ensure_ascii=False, indent=2))
        audit = cross_audit(self.world)
        self.assertTrue(audit["ok"], [c for c in audit["checks"] if not c["ok"]])


# ---------------------------------------------------------------------------
# The shipped demo script must run end-to-end
# ---------------------------------------------------------------------------

class TestDemoScript(unittest.TestCase):
    def test_run_demo_exits_zero_and_prints_success(self):
        script = ROOT / "run_demo.py"
        self.assertTrue(script.exists())
        proc = subprocess.run(
            [sys.executable, str(script)], cwd=str(ROOT),
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 0,
                         f"STDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}")
        self.assertIn("全部不变量检查通过", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
