"""Cross-party reconciliation / audit helpers.

After both locker systems have restarted and replayed their outboxes, the
school can reconcile three independent views of the claimed facts:

* the Verifier's atomic claim table (one winning claim per ``tag``);
* each locker's signed WAL (which cabinet actually opened);
* the Issuer's anonymous lifecycle ledger (borrowed / returned records).

A mismatch here would indicate a lost or duplicated opening.
"""

from __future__ import annotations

from typing import Any, Dict, List

from . import protocol as p


def cross_audit(world: Any) -> Dict[str, Any]:
    issuer = world.issuer
    verifier = world.verifier
    lockers = world.all_lockers()

    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    claims = verifier.all_claims()
    records = issuer.all_anonymous_records()

    # Collect every BORROW event from every locker WAL.
    borrow_by_tag: Dict[str, List[Dict[str, Any]]] = {}
    for locker in lockers:
        for body in locker.wal_bodies():
            if body.get("type") == "BORROW":
                borrow_by_tag.setdefault(body["tag"], []).append({
                    "locker_id": locker.locker_id,
                    "event_id": body["event_id"],
                    "claim_id": body.get("claim_id"),
                    "instrument_id": body.get("instrument_id"),
                })

    # 1. Each claimed tag has exactly one BORROW fact, at the claiming locker.
    for tag, claim in claims.items():
        events = borrow_by_tag.get(tag, [])
        add(
            f"exactly_one_open_{tag}",
            len(events) == 1,
            {"claim_locker": claim["locker_id"], "wal_events": events},
        )
        if len(events) == 1:
            ev = events[0]
            add(
                f"claim_matches_wal_{tag}",
                ev["locker_id"] == claim["locker_id"]
                and ev["claim_id"] == claim["claim_id"],
                {"claim": claim["claim_id"], "wal": ev},
            )
        add(
            f"issuer_ledger_has_claim_{tag}",
            tag in records and records[tag].get("state") in ("BORROWED", "RETURNED"),
            {"state": records.get(tag, {}).get("state")},
        )

    # 2. Every WAL borrow is backed by a Verifier claim.
    for tag, events in borrow_by_tag.items():
        add(f"wal_borrow_has_claim_{tag}", tag in claims,
            {"events": events})

    # 3. No tag was opened by both lockers (defence in depth).
    for tag, events in borrow_by_tag.items():
        lockers_seen = {e["locker_id"] for e in events}
        add(f"no_cross_locker_double_open_{tag}", len(lockers_seen) == 1,
            {"lockers": sorted(lockers_seen)})

    # 4. RETURN events move the Issuer record to RETURNED exactly once.
    for tag, rec in records.items():
        returned = rec.get("state") == "RETURNED"
        has_return_event = rec.get("return_event") is not None
        add(f"return_state_consistent_{tag}", returned == has_return_event,
            {"state": rec.get("state")})

    ok = all(c["ok"] for c in checks)
    return {
        "ok": ok,
        "claim_count": len(claims),
        "borrow_tag_count": len(borrow_by_tag),
        "anonymous_record_count": len(records),
        "checks": checks,
    }
