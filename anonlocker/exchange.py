"""互换服务 (Instrument Exchange Service) — the new exchange entry point.

This service sits beside the existing anonymous borrowing simulation and
adds the rehearsal-time swap protocol on top of the unchanged weekly
credential / locker / payment flow:

* The school registers participating physical items with their categories
  (``catalog``).
* A student authenticates with their own current-week anonymous credential
  (the same sealed ``anon_credential`` the lockers verify); the service maps
  the credential's weekly ``tag`` to the item currently in hand via the
  Issuer's anonymous ledger plus its own settlement history.  It never stores
  a real student id.
* Each borrowing (``tag``) has at most one live intent.  An intent offers the
  physical item currently held and lists acceptable categories.
* A match input is at most ``MAX_BATCH = 18`` intents.  The pure optimizer
  :func:`find_best_cycle_solution` finds disjoint 2-/3-person cycles and
  applies the required deterministic ordering:
  1. maximise the number of people covered;
  2. among ties, minimise the registration-sequence tuple of selected
     intents (registration order);
  3. if still tied, minimise the lexicographic sequence of received item
     ids in that same registration order.
* Every emitted cycle is an independent pending ``plan`` (ring).  Each
  participant confirms only their own plan view with their own credential.
  The last confirmation runs in the same locked transaction as the simulated
  handover: holdings move to the received items and the cycle's intents are
  consumed.  Before that point every holder still owns the original item.
* Withdraw / re-register / an accepted return / week rollover invalidate the
  related pending plans; surviving intents return to the matchable pool and
  all old confirmations are discarded.

All mutating entries are request-id idempotent via
:class:`anonlocker.idempotency.IdempotencyStore`; the unified
:meth:`ExchangeService.call` dispatcher is the HTTP-isomorphic backend entry.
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

EXCHANGE_SERVICE_ID = "exchange-main"
MAX_BATCH = 18

# Intent lifecycle
I_ACTIVE = "ACTIVE"          # registered, no pending plan, matchable
I_PENDING = "PENDING"       # selected into a pending plan
I_DEALT = "DEALT"           # consumed by a settled cycle
I_WITHDRAWN = "WITHDRAWN"
I_SUPERSEDED = "SUPERSEDED"  # replaced by a re-registration
I_RETURNED = "RETURNED"      # the underlying borrowing was returned
I_EXPIRED = "EXPIRED"       # week rolled over
I_RECALLED = "RECALLED"     # offered item was recalled and handed via replacement

TERMINAL_INTENT_STATUSES = {
    I_DEALT, I_WITHDRAWN, I_SUPERSEDED, I_RETURNED, I_EXPIRED, I_RECALLED,
}

# Plan lifecycle
PLAN_PENDING = "PENDING"
PLAN_SETTLED = "SETTLED"
PLAN_INVALID = "INVALID"


# ---------------------------------------------------------------------------
# Deterministic matching optimizer (pure; independently testable)
# ---------------------------------------------------------------------------

def find_best_cycle_solution(vertices: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Find the optimal disjoint collection of 2-/3-cycles.

    ``vertices`` are intent dicts with ``intent_id``, ``seq`` (monotonic
    registration order), ``offer_item_id``, ``offer_category`` and
    ``want_categories``.  A directed edge giver->receiver exists when the
    giver's offered category is in the receiver's accepted categories.

    The result is the unique solution selected by the spec's ordering:
      1. maximise the number of covered people;
      2. minimise the registration-sequence tuple of the selected intents;
      3. minimise the lexicographic sequence of received item ids in that
         same registration order.

    Implementation: a bitmask DP over the <=18 vertices.  The three
    comparison levels are encoded as additive integer codes so each DP
    transition is O(1) with no tuple merging:

    * ``sub_code`` is the fixed-width membership vector with the earliest
      registration rank as the most significant digit; among equal-size
      selected sets, maximising it is exactly the lexicographically smallest
      sorted registration-rank sequence (ranks preserve ``seq`` order even
      when sequence numbers have gaps).
    * ``recv_code`` packs each recipient's lexicographic item-rank into its
      fixed registration-order slot (base ``distinct_items+1``); among the
      same selected set, minimising it is the lexicographically smallest
      received-item-id sequence.
    """
    verts = sorted(vertices, key=lambda v: (int(v["seq"]), v["intent_id"]))
    m = len(verts)
    if m == 0:
        return {"rings": [], "coverage": 0, "key": [0, (), ()]}

    offer_item = [v["offer_item_id"] for v in verts]
    offer_cat = [v["offer_category"] for v in verts]
    wants = [set(v.get("want_categories") or []) for v in verts]

    # Lexicographic rank of every distinct offered item id (string order).
    item_rank = {iid: i for i, iid in enumerate(sorted(set(offer_item)))}
    item_base = len(item_rank) + 1
    recv_slot_weight = [item_base ** (m - 1 - r) for r in range(m)]

    adj = [[False] * m for _ in range(m)]
    for i in range(m):
        for j in range(m):
            if i != j and offer_cat[i] in wants[j]:
                adj[i][j] = True

    # Compact candidate cycle tables (both 3-cycle orientations included).
    c_mask: List[int] = []
    c_size: List[int] = []
    c_sub_code: List[int] = []
    c_recv_code: List[int] = []
    c_ranks: List[tuple] = []
    c_traversal: List[tuple] = []
    c_pairs: List[tuple] = []  # ((recipient_rank, received_item_id), ...)
    seen_cand = set()

    def add_candidate(traversal: tuple) -> None:
        member_ranks = tuple(sorted(traversal))
        identity = (len(traversal), traversal)
        if identity in seen_cand:
            return
        seen_cand.add(identity)

        mask = 0
        sub_code = 0
        for r in member_ranks:
            mask |= 1 << r
            sub_code |= 1 << (m - 1 - r)

        recv_code = 0
        pairs = []
        k = len(traversal)
        for pos, r in enumerate(traversal):
            pred = traversal[(pos - 1) % k]
            received_item = offer_item[pred]
            recv_code += item_rank[received_item] * recv_slot_weight[r]
            pairs.append((r, received_item))

        c_mask.append(mask)
        c_size.append(k)
        c_sub_code.append(sub_code)
        c_recv_code.append(recv_code)
        c_ranks.append(member_ranks)
        c_traversal.append(tuple(traversal))
        c_pairs.append(tuple(pairs))

    # ---- 2-cycles (orientation assignment is unique for a mutual pair) -----
    for i in range(m):
        for j in range(i + 1, m):
            if adj[i][j] and adj[j][i]:
                add_candidate((i, j))

    # ---- 3-cycles (both directed orientations are distinct assignments) ----
    for i in range(m):
        for j in range(m):
            if j == i or not adj[i][j]:
                continue
            for k in range(m):
                if k == i or k == j:
                    continue
                if not (adj[j][k] and adj[k][i]):
                    continue
                triple = (i, j, k)
                start_pos = min(range(3), key=lambda d: triple[d])
                rotation = tuple(triple[(start_pos + d) % 3] for d in range(3))
                add_candidate(rotation)

    rings_by_min: List[List[int]] = [[] for _ in range(m)]
    for ci, ranks in enumerate(c_ranks):
        rings_by_min[min(ranks)].append(ci)

    size = 1 << m
    best_cov = [0] * size
    best_sub = [0] * size
    best_recv = [0] * size
    parent_cand = [-1] * size   # chosen candidate index, or -1 (low unused)
    parent_sub = [0] * size     # submask the best transition builds on

    for mask in range(1, size):
        low_bit = mask & -mask
        low = low_bit.bit_length() - 1

        # Branch A: the lowest-ranked vertex of this mask is unused.
        sub0 = mask ^ low_bit
        bc = best_cov[sub0]
        bs = best_sub[sub0]
        br = best_recv[sub0]
        pc = -1
        ps = sub0

        # Branch B: low belongs to exactly one cycle whose minimum rank is low.
        for ci in rings_by_min[low]:
            cm = c_mask[ci]
            if cm & ~mask:  # cycle members must all lie in this mask
                continue
            sub = mask ^ cm  # cm is a subset of mask here
            cov = c_size[ci] + best_cov[sub]
            sub_code = c_sub_code[ci] + best_sub[sub]
            recv_code = c_recv_code[ci] + best_recv[sub]

            better = cov > bc
            if not better and cov == bc:
                if sub_code > bs:
                    better = True
                elif sub_code == bs and recv_code < br:
                    better = True
            if better:
                bc, bs, br = cov, sub_code, recv_code
                pc, ps = ci, sub

        best_cov[mask] = bc
        best_sub[mask] = bs
        best_recv[mask] = br
        parent_cand[mask] = pc
        parent_sub[mask] = ps

    # ---- reconstruct the winning collection ------------------------------
    full = size - 1
    chosen: List[int] = []
    walk = full
    while walk:
        ci = parent_cand[walk]
        if ci >= 0:
            chosen.append(ci)
        walk = parent_sub[walk]

    chosen.sort(key=lambda ci: min(c_ranks[ci]))

    recv_item_by_rank: Dict[int, str] = {}
    rings_out: List[Dict[str, Any]] = []
    selected_ranks: List[int] = []
    for ci in chosen:
        traversal = c_traversal[ci]
        for r, item_id in c_pairs[ci]:
            recv_item_by_rank[r] = item_id
        selected_ranks.extend(c_ranks[ci])
        rings_out.append({
            "size": c_size[ci],
            "traversal": [verts[r]["intent_id"] for r in traversal],
            "members": [verts[r]["intent_id"] for r in c_ranks[ci]],
            "receive": {
                verts[r]["intent_id"]: item_id for r, item_id in c_pairs[ci]
            },
        })

    selected_ranks.sort()
    coverage = len(selected_ranks)
    seq_tuple = tuple(int(verts[r]["seq"]) for r in selected_ranks)
    recv_tuple = tuple(recv_item_by_rank[r] for r in selected_ranks)
    return {
        "rings": rings_out,
        "coverage": coverage,
        "key": [-coverage, seq_tuple, recv_tuple],
    }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

def exchange_event_body(event_type: str, week: int, ts: int,
                        event_id: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "kind": "exchange_event",
        "v": 1,
        "service": EXCHANGE_SERVICE_ID,
        "event_id": event_id or p.new_id("exev-"),
        "type": event_type,
        "week": int(week),
        "ts": int(ts),
    }
    body.update(extra)
    return body


class ExchangeService:
    """Durable, thread-safe exchange backend with a unified ``call`` entry."""

    def __init__(self, state_dir: str | Path, signing_key: KeyPair,
                 issuer_public_hex: str, clock: Any, issuer: Any = None):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key = signing_key
        self.public_hex = signing_key.public_hex
        self.issuer_public_hex = issuer_public_hex
        self.clock = clock
        self.issuer = issuer
        # Optional recall coordinator (duck-typed); recall blocking is driven
        # by the catalog ``recall_id`` data marker so no lock-order callback is
        # needed from inside this service's locked sections.
        self.recall: Any = None

        self._lock = threading.RLock()
        self.state_path = self.dir / "exchange_state.json"
        self.events_path = self.dir / "events.jsonl"
        self.key_path = self.dir / "key.json"

        # Persist the signing key so a restart reconstructs the same service.
        atomic_write_json(self.key_path, {
            "service": EXCHANGE_SERVICE_ID,
            "seed_hex": signing_key.seed_hex,
        })

        self._state: Dict[str, Any] = read_json(self.state_path, default=None) or {}
        self._state.setdefault("seq", 0)
        self._state.setdefault("catalog", {})      # instrument_id -> item record
        self._state.setdefault("intents", {})      # intent_id -> intent
        self._state.setdefault("plans", {})         # plan_id -> ring plan
        self._state.setdefault("holdings", {})     # tag -> current holding
        self._state.setdefault("tag_intent", {})    # tag -> latest intent_id
        self._state.setdefault("enabled_lockers", [])
        self._persist()

        self._idem = IdempotencyStore(self.dir / "requests.json", clock)

    # ------------------------------------------------------------- restart
    @classmethod
    def restart(cls, state_dir: str | Path, issuer_public_hex: str,
                clock: Any, issuer: Any = None) -> "ExchangeService":
        key_doc = read_json(Path(state_dir) / "key.json")
        if not key_doc or "seed_hex" not in key_doc:
            raise FileNotFoundError(f"no persisted exchange key in {state_dir}")
        key = KeyPair.from_seed_hex(key_doc["seed_hex"])
        return cls(state_dir, key, issuer_public_hex, clock, issuer=issuer)

    def attach_issuer(self, issuer: Any) -> None:
        self.issuer = issuer

    # ----------------------------------------------------------- persistence
    def _persist(self) -> None:
        atomic_write_json(self.state_path, self._state)

    def _record_event(self, event_type: str, **extra: Any) -> str:
        # Callers may pass ``week=`` in extras to record the week a domain
        # fact belongs to (e.g. a week-1 plan invalidated at rollover); the
        # default is the current simulated clock week.
        week = int(extra.pop("week", self.clock.week))
        body = exchange_event_body(event_type, week, self.clock.now(), **extra)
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

    # --------------------------------------------------------------- auth
    def _auth_credential(self, credential: Any,
                         require_current_week: bool) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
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

    # -------------------------------------------------------------- catalog
    def register_catalog(self, items: List[Dict[str, Any]],
                          request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"items": [dict(i) for i in (items or [])]}
        return self._idem_run(
            request_id, "register_catalog", content,
            lambda: self._register_catalog_locked(items),
        )

    def _register_catalog_locked(self, items: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
        with self._lock:
            if not isinstance(items, list) or not items:
                return {"ok": False, "reason": p.BAD_REQUEST,
                        "detail": "items must be a non-empty list"}
            added: List[str] = []
            unchanged: List[str] = []
            for item in items:
                iid = item.get("instrument_id") if isinstance(item, dict) else None
                cat = item.get("category") if isinstance(item, dict) else None
                if not isinstance(iid, str) or not iid.strip() \
                        or not isinstance(cat, str) or not cat.strip():
                    return {"ok": False, "reason": p.BAD_REQUEST,
                            "detail": f"bad catalog item: {item!r}"}
                iid, cat = iid.strip(), cat.strip()
                old = self._state["catalog"].get(iid)
                if old is not None and old["category"] != cat:
                    return {"ok": False, "reason": p.CATALOG_CONFLICT,
                            "instrument_id": iid,
                            "existing_category": old["category"],
                            "new_category": cat}
                if old is None:
                    self._state["catalog"][iid] = {
                        "instrument_id": iid, "category": cat,
                        "registered_at": self.clock.now(),
                    }
                    added.append(iid)
                else:
                    unchanged.append(iid)
            self._persist()
            self._record_event(
                "CATALOG_REGISTERED", added=added, unchanged=unchanged,
                categories=sorted({c["category"] for c in self._state["catalog"].values()}),
            )
            return {
                "ok": True,
                "catalog_size": len(self._state["catalog"]),
                "added": added, "unchanged": unchanged,
            }

    def catalog(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._state["catalog"].items()}

    def _known_categories(self) -> set:
        return {c["category"] for c in self._state["catalog"].values()}

    def _catalog_category(self, instrument_id: str) -> Optional[str]:
        rec = self._state["catalog"].get(instrument_id)
        return rec["category"] if rec else None

    # ------------------------------------------------------ library switch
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

    # ------------------------------------------------------------- intents
    @staticmethod
    def _student_intent_view(intent: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "intent_id": intent["intent_id"],
            "seq": intent["seq"],
            "week": intent["week"],
            "offer_item_id": intent["offer_item_id"],
            "offer_category": intent["offer_category"],
            "want_categories": list(intent["want_categories"]),
            "status": intent["status"],
            "ring_id": intent.get("ring_id"),
        }

    def _normalize_wants(self, want: Any) -> Any:
        if not isinstance(want, list) or not want:
            return {"ok": False, "reason": p.BAD_REQUEST,
                    "detail": "want_categories must be a non-empty list of categories"}
        known = self._known_categories()
        normalized: List[str] = []
        for cat in want:
            if not isinstance(cat, str) or not cat.strip():
                return {"ok": False, "reason": p.BAD_REQUEST,
                        "detail": "each wanted category must be a non-empty string"}
            cat = cat.strip()
            if cat not in known:
                return {"ok": False, "reason": p.UNKNOWN_CATEGORY,
                        "category": cat, "known_categories": sorted(known)}
            if cat not in normalized:
                normalized.append(cat)
        return normalized

    def register_intent(self, credential: Dict[str, Any],
                        want_categories: List[str],
                        request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"credential": credential,
                   "want_categories": list(want_categories or [])}
        return self._idem_run(
            request_id, "register_intent", content,
            lambda: self._register_intent_locked(credential, want_categories),
        )

    def _register_intent_locked(self, credential: Any,
                                want_categories: Any) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, True)
            if err is not None:
                return err
            tag = cred["tag"]
            week = int(cred["week"])

            wants = self._normalize_wants(want_categories)
            if isinstance(wants, dict):
                return wants

            old_id = self._state["tag_intent"].get(tag)
            old = self._state["intents"].get(old_id) if old_id else None
            if old is not None and old["status"] in (I_ACTIVE, I_PENDING):
                return {
                    "ok": False,
                    "reason": p.INTENT_EXISTS,
                    "intent_id": old["intent_id"],
                    "status": old["status"],
                    "hint": "use withdraw_intent or reregister_intent",
                }
            replaces = old["intent_id"] if old is not None else None
            return self._create_intent_locked(
                tag, week, cred.get("cred_id"), wants, replaces=replaces,
            )

    def _create_intent_locked(self, tag: str, week: int, cred_id: Optional[str],
                              wants: List[str], replaces: Optional[str]) -> Dict[str, Any]:
        holding = self._state["holdings"].get(tag)
        if holding is None:
            # The borrow fact must have gone through the original locker
            # flow and reached the Issuer ledger (i.e. unreported cabinet
            # openings become usable only after reconciliation).
            if self.issuer is None:
                return {"ok": False, "reason": p.NO_BORROW_RECORD}
            rec = self.issuer.get_record(tag)
            if rec is None:
                return {"ok": False, "reason": p.ITEM_NOT_BORROWED,
                        "detail": "no reconciled borrow record for this credential yet"}
            if rec.get("state") != "BORROWED":
                return {"ok": False, "reason": p.ITEM_NOT_BORROWED,
                        "ledger_state": rec.get("state")}
            item_id = rec["borrow_event"].get("instrument_id")
            category = self._catalog_category(item_id)
            if category is None:
                return {"ok": False, "reason": p.ITEM_NOT_REGISTERED,
                        "instrument_id": item_id}
            holding = {
                "tag": tag,
                "week": int(rec.get("week", week)),
                "item_id": item_id,
                "category": category,
                "origin": "borrow",
                "original_item_id": item_id,
                "original_category": category,
                "status": "HELD",
                "last_deal_id": None,
                "returned_at": None,
                "updated_at": self.clock.now(),
            }
            self._state["holdings"][tag] = holding
        else:
            if holding.get("status") != "HELD":
                return {"ok": False, "reason": p.ITEM_NOT_BORROWED,
                        "holding_status": holding.get("status")}
            item_id = holding["item_id"]
            category = holding["category"]
            if self._catalog_category(item_id) is None:
                return {"ok": False, "reason": p.ITEM_NOT_REGISTERED,
                        "instrument_id": item_id}

        # A recalled physical item has left the exchange pool: no new intent
        # may offer it while the recall case is open (the catalog marker is
        # cleared only when repair is confirmed).
        catalog_rec = self._state["catalog"].get(item_id)
        if catalog_rec is not None and catalog_rec.get("recall_id"):
            return {"ok": False, "reason": p.RECALL_ITEM_BLOCKED,
                    "instrument_id": item_id,
                    "recall_id": catalog_rec.get("recall_id")}

        # One physical item can be offered by at most one live intent.
        for other_id, other in self._state["intents"].items():
            if (other["tag"] != tag
                    and other["status"] in (I_ACTIVE, I_PENDING)
                    and other["offer_item_id"] == item_id):
                return {"ok": False, "reason": p.ITEM_ALREADY_OFFERED,
                        "instrument_id": item_id, "other_intent_id": other_id}

        self._state["seq"] += 1
        seq = int(self._state["seq"])
        intent = {
            "intent_id": p.new_id("int-"),
            "seq": seq,
            "week": week,
            "tag": tag,
            "cred_id": cred_id,
            "offer_item_id": item_id,
            "offer_category": category,
            "want_categories": wants,
            "status": I_ACTIVE,
            "ring_id": None,
            "replaces": replaces,
            "created_at": self.clock.now(),
            "updated_at": self.clock.now(),
        }
        self._state["intents"][intent["intent_id"]] = intent
        self._state["tag_intent"][tag] = intent["intent_id"]
        self._persist()
        self._record_event(
            "INTENT_REGISTERED", intent_id=intent["intent_id"], seq=seq, tag=tag,
            week=week, offer_item_id=item_id, offer_category=category,
            want_categories=wants,
        )
        return {"ok": True, "intent": self._student_intent_view(intent), "seq": seq}

    # ------------------------------------------------------------- withdraw
    def withdraw_intent(self, credential: Dict[str, Any],
                        request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"credential": credential}
        return self._idem_run(
            request_id, "withdraw_intent", content,
            lambda: self._withdraw_locked(credential),
        )

    def _withdraw_locked(self, credential: Any) -> Dict[str, Any]:
        with self._lock:
            # Withdraw is allowed even across the week boundary (the ticket
            # signature still identifies the borrowing); week expiry itself
            # is handled by rollover_week.
            cred, err = self._auth_credential(credential, False)
            if err is not None:
                return err
            tag = cred["tag"]
            intent = self._current_intent(tag)
            if intent is None:
                return {"ok": False, "reason": p.INTENT_NOT_ACTIVE,
                        "detail": "no intent registered for this credential"}

            invalidated: List[Dict[str, Any]] = []
            if intent["status"] == I_PENDING and intent.get("ring_id"):
                summary = self._invalidate_plan_locked(
                    intent["ring_id"], "withdraw", by_tag=tag,
                )
                if summary:
                    invalidated.append(summary)

            if intent["status"] in (I_ACTIVE, I_PENDING):
                intent["status"] = I_WITHDRAWN
                intent["ring_id"] = None
                intent["updated_at"] = self.clock.now()
                self._persist()
                self._record_event(
                    "INTENT_WITHDRAWN", intent_id=intent["intent_id"], tag=tag,
                    invalidated_plans=[s["plan_id"] for s in invalidated],
                )
                return {
                    "ok": True,
                    "withdrawn_intent_id": intent["intent_id"],
                    "status": I_WITHDRAWN,
                    "invalidated_plans": invalidated,
                }
            return {
                "ok": False, "reason": p.INTENT_NOT_ACTIVE,
                "intent_id": intent["intent_id"], "status": intent["status"],
            }

    # ------------------------------------------------------------ reregister
    def reregister_intent(self, credential: Dict[str, Any],
                          want_categories: List[str],
                          request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"credential": credential,
                   "want_categories": list(want_categories or [])}
        return self._idem_run(
            request_id, "reregister_intent", content,
            lambda: self._reregister_locked(credential, want_categories),
        )

    def _reregister_locked(self, credential: Any,
                           want_categories: Any) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, True)
            if err is not None:
                return err
            tag = cred["tag"]
            wants = self._normalize_wants(want_categories)
            if isinstance(wants, dict):
                return wants

            old = self._current_intent(tag)
            invalidated: List[Dict[str, Any]] = []
            superseded_id: Optional[str] = None
            if old is not None and old["status"] in (I_ACTIVE, I_PENDING):
                if old["status"] == I_PENDING and old.get("ring_id"):
                    summary = self._invalidate_plan_locked(
                        old["ring_id"], "reregister", by_tag=tag,
                    )
                    if summary:
                        invalidated.append(summary)
                old["status"] = I_SUPERSEDED
                old["ring_id"] = None
                old["updated_at"] = self.clock.now()
                superseded_id = old["intent_id"]
                self._persist()
                self._record_event(
                    "INTENT_REREGISTERED", old_intent_id=superseded_id, tag=tag,
                    invalidated_plans=[s["plan_id"] for s in invalidated],
                )

            created = self._create_intent_locked(
                tag, int(cred["week"]), cred.get("cred_id"), wants,
                replaces=superseded_id,
            )
            if not created.get("ok"):
                return created
            created["superseded_intent_id"] = superseded_id
            created["invalidated_plans"] = invalidated
            return created

    def _current_intent(self, tag: str) -> Optional[Dict[str, Any]]:
        iid = self._state["tag_intent"].get(tag)
        return self._state["intents"].get(iid) if iid else None

    # --------------------------------------------------------- plan lifecycle
    def _invalidate_plan_locked(self, plan_id: str, reason: str,
                                by_tag: Optional[str] = None,
                                locker_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        plan = self._state["plans"].get(plan_id)
        if plan is None or plan.get("status") != PLAN_PENDING:
            return None
        plan["status"] = PLAN_INVALID
        plan["invalid_reason"] = reason
        plan["invalidated_at"] = self.clock.now()
        if by_tag is not None:
            plan["invalidated_by_tag"] = by_tag
        if locker_id is not None:
            plan["return_locker"] = locker_id

        freed: List[str] = []
        for member in plan["members"]:
            intent = self._state["intents"].get(member["intent_id"])
            if intent is not None and intent["status"] == I_PENDING:
                intent["status"] = I_ACTIVE
                intent["ring_id"] = None
                intent["updated_at"] = self.clock.now()
                freed.append(member["intent_id"])
        self._persist()
        self._record_event(
            "PLAN_INVALIDATED", plan_id=plan_id, match_id=plan.get("match_id"),
            reason=reason, by_tag=by_tag, locker_id=locker_id, freed_intents=freed,
            plan_week=plan.get("week"),
        )
        return {
            "plan_id": plan_id,
            "status": PLAN_INVALID,
            "reason": reason,
            "freed_intent_ids": freed,
        }

    # ---------------------------------------------------------------- match
    def match(self, intent_ids: List[str],
              request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"intent_ids": list(intent_ids or [])}
        return self._idem_run(
            request_id, "match", content,
            lambda: self._match_locked(intent_ids),
        )

    def _match_locked(self, intent_ids: Any) -> Dict[str, Any]:
        with self._lock:
            if not isinstance(intent_ids, list) or not intent_ids:
                return {"ok": False, "reason": p.BATCH_EMPTY}
            if len(intent_ids) > MAX_BATCH:
                return {
                    "ok": False, "reason": p.BATCH_TOO_LARGE,
                    "limit": MAX_BATCH, "received": len(intent_ids),
                }

            skipped: List[Dict[str, Any]] = []
            vertices: List[Dict[str, Any]] = []
            seen_batch = set()
            for iid in intent_ids:
                if not isinstance(iid, str) or not iid:
                    skipped.append({"intent_id": iid, "reason": p.BAD_REQUEST})
                    continue
                if iid in seen_batch:
                    skipped.append({"intent_id": iid, "reason": p.BAD_REQUEST,
                                    "detail": "duplicate intent id in batch"})
                    continue
                seen_batch.add(iid)

                intent = self._state["intents"].get(iid)
                if intent is None:
                    skipped.append({"intent_id": iid, "reason": p.UNKNOWN_INTENT})
                    continue
                if intent["status"] == I_PENDING or intent.get("ring_id"):
                    skipped.append({
                        "intent_id": iid,
                        "reason": p.INTENT_HAS_PENDING_PLAN,
                        "ring_id": intent.get("ring_id"),
                    })
                    continue
                if intent["status"] != I_ACTIVE:
                    skipped.append({
                        "intent_id": iid, "reason": p.INTENT_NOT_ACTIVE,
                        "status": intent["status"],
                    })
                    continue
                if int(intent["week"]) != int(self.clock.week):
                    skipped.append({
                        "intent_id": iid, "reason": p.INTENT_WEEK_MISMATCH,
                        "week": intent["week"],
                    })
                    continue
                holding = self._state["holdings"].get(intent["tag"])
                if (holding is None or holding.get("status") != "HELD"
                        or holding.get("item_id") != intent["offer_item_id"]):
                    skipped.append({"intent_id": iid,
                                    "reason": p.INTENT_ITEM_NOT_HELD})
                    continue
                if self._catalog_category(intent["offer_item_id"]) is None:
                    skipped.append({"intent_id": iid, "reason": p.ITEM_NOT_REGISTERED})
                    continue
                offer_cat_rec = self._state["catalog"].get(intent["offer_item_id"])
                if offer_cat_rec is not None and offer_cat_rec.get("recall_id"):
                    skipped.append({
                        "intent_id": iid,
                        "reason": p.RECALL_ITEM_BLOCKED,
                        "instrument_id": intent["offer_item_id"],
                        "recall_id": offer_cat_rec.get("recall_id"),
                    })
                    continue

                vertices.append({
                    "intent_id": iid,
                    "seq": int(intent["seq"]),
                    "tag": intent["tag"],
                    "offer_item_id": intent["offer_item_id"],
                    "offer_category": intent["offer_category"],
                    "want_categories": list(intent["want_categories"]),
                })

            choice = find_best_cycle_solution(vertices)
            if not choice["rings"]:
                return {
                    "ok": True, "match_id": None,
                    "week": int(self.clock.week),
                    "input_count": len(intent_ids),
                    "eligible_count": len(vertices),
                    "coverage": 0,
                    "skipped": skipped,
                    "rings": [],
                }

            match_id = p.new_id("match-")
            vby_id = {v["intent_id"]: v for v in vertices}
            item_giver = {v["offer_item_id"]: v for v in vertices}
            rings_view: List[Dict[str, Any]] = []

            for ring in choice["rings"]:
                plan_id = p.new_id("plan-")
                members: List[Dict[str, Any]] = []
                for mid in ring["members"]:  # registration order
                    v = vby_id[mid]
                    receive_item = ring["receive"][mid]
                    giver = item_giver[receive_item]
                    members.append({
                        "intent_id": mid,
                        "seq": v["seq"],
                        "tag": v["tag"],
                        "give_item_id": v["offer_item_id"],
                        "give_category": v["offer_category"],
                        "receive_item_id": receive_item,
                        "receive_category": giver["offer_category"],
                        "confirmed": False,
                        "confirmed_at": None,
                        "confirm_request_id": None,
                    })
                plan = {
                    "plan_id": plan_id,
                    "match_id": match_id,
                    "week": int(self.clock.week),
                    "created_at": self.clock.now(),
                    "status": PLAN_PENDING,
                    "cycle_size": ring["size"],
                    "members": members,
                    "invalid_reason": None,
                    "invalidated_at": None,
                    "settled_at": None,
                    "deal_id": None,
                    "settlement": None,
                }
                self._state["plans"][plan_id] = plan
                for member in members:
                    intent = self._state["intents"][member["intent_id"]]
                    intent["status"] = I_PENDING
                    intent["ring_id"] = plan_id
                    intent["updated_at"] = self.clock.now()
                rings_view.append(self._backend_plan_view(plan))

            self._persist()
            self._record_event(
                "MATCH_CREATED", match_id=match_id, week=int(self.clock.week),
                plan_ids=[r["plan_id"] for r in rings_view],
                coverage=choice["coverage"],
                eligible_count=len(vertices), input_count=len(intent_ids),
                tie_key=choice["key"],
            )
            return {
                "ok": True,
                "match_id": match_id,
                "week": int(self.clock.week),
                "input_count": len(intent_ids),
                "eligible_count": len(vertices),
                "coverage": choice["coverage"],
                "tie_key": choice["key"],
                "skipped": skipped,
                "rings": rings_view,
            }

    # ------------------------------------------------------------ confirmation
    def confirm_plan(self, credential: Dict[str, Any], plan_id: str,
                     request_id: Optional[str] = None) -> Dict[str, Any]:
        content = {"credential": credential, "plan_id": plan_id}
        return self._idem_run(
            request_id, "confirm_plan", content,
            lambda: self._confirm_locked(credential, plan_id, request_id),
        )

    def _confirm_locked(self, credential: Any, plan_id: str,
                        request_id: Optional[str]) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, True)
            if err is not None:
                return err
            tag = cred["tag"]
            plan = self._state["plans"].get(plan_id)
            if plan is None:
                return {"ok": False, "reason": p.UNKNOWN_PLAN, "plan_id": plan_id}
            member = next((m for m in plan["members"] if m["tag"] == tag), None)
            if member is None:
                # Random plan ids make this an unguessable capability; still
                # do not reveal whether the plan exists.
                return {"ok": False, "reason": p.NOT_A_PARTICIPANT, "plan_id": plan_id}
            if plan["status"] == PLAN_INVALID:
                return {"ok": False, "reason": p.PLAN_INVALIDATED,
                        "plan_id": plan_id,
                        "invalid_reason": plan.get("invalid_reason")}
            if plan["status"] == PLAN_SETTLED:
                return {"ok": False, "reason": p.PLAN_ALREADY_SETTLED,
                        "plan_id": plan_id, "deal_id": plan.get("deal_id")}
            if member["confirmed"]:
                return {"ok": False, "reason": p.ALREADY_CONFIRMED, "plan_id": plan_id}

            member["confirmed"] = True
            member["confirmed_at"] = self.clock.now()
            member["confirm_request_id"] = request_id
            confirmed_count = sum(1 for m in plan["members"] if m["confirmed"])
            total = len(plan["members"])
            self._persist()
            self._record_event(
                "PLAN_CONFIRMED", plan_id=plan_id, tag=tag,
                confirmed_count=confirmed_count, total=total,
                request_id=request_id,
            )

            if confirmed_count < total:
                return {
                    "ok": True, "confirmed": True, "settled": False,
                    "plan_status": PLAN_PENDING, "plan_id": plan_id,
                    "confirmed_count": confirmed_count, "total": total,
                    "my_view": self.participant_plan_view(plan, tag),
                }

            # The last confirmation is processed together with the simulated
            # handover: one locked transaction moves every holding and consumes
            # every intent in this ring.
            deal_id = self._settle_plan_locked(plan)
            return {
                "ok": True, "confirmed": True, "settled": True,
                "plan_status": PLAN_SETTLED, "plan_id": plan_id,
                "deal_id": deal_id,
                "handover": "LAST_CONFIRMATION_AND_HANDOVER_DONE "
                            "(simulation only; no cabinet opening)",
                "my_view": self.participant_plan_view(plan, tag),
            }

    def _settle_plan_locked(self, plan: Dict[str, Any]) -> str:
        deal_id = p.new_id("deal-")
        transfers: List[Dict[str, Any]] = []
        now = self.clock.now()
        for member in plan["members"]:
            tag = member["tag"]
            holding = self._state["holdings"].get(tag)
            if holding is None or holding.get("item_id") != member["give_item_id"]:
                # Under the single service lock this cannot happen; raise so
                # the backend entry surfaces an internal inconsistency rather
                # than silently transferring the wrong item.
                raise RuntimeError(
                    f"settle {plan['plan_id']}: holding for {tag} no longer "
                    f"matches offered {member['give_item_id']}"
                )
            holding["item_id"] = member["receive_item_id"]
            holding["category"] = member["receive_category"]
            holding["origin"] = "swap"
            holding["last_deal_id"] = deal_id
            holding["status"] = "HELD"
            holding["updated_at"] = now

            intent = self._state["intents"][member["intent_id"]]
            intent["status"] = I_DEALT
            intent["updated_at"] = now

            transfers.append({
                "tag": tag,
                "intent_id": member["intent_id"],
                "given_item_id": member["give_item_id"],
                "given_category": member["give_category"],
                "received_item_id": member["receive_item_id"],
                "received_category": member["receive_category"],
            })

        plan["status"] = PLAN_SETTLED
        plan["settled_at"] = now
        plan["deal_id"] = deal_id
        plan["settlement"] = {"deal_id": deal_id, "at": now, "transfers": transfers}
        self._persist()
        self._record_event(
            "PLAN_SETTLED", plan_id=plan["plan_id"], match_id=plan.get("match_id"),
            deal_id=deal_id, cycle_size=plan["cycle_size"], transfers=transfers,
        )
        return deal_id

    # ------------------------------------------------------- return integration
    def accept_return(self, tag: str, presented_item_id: Any,
                      locker_id: str) -> Dict[str, Any]:
        """Cabinet-side item check inside the existing return flow.

        Atomically verifies that ``presented_item_id`` is the physical item
        this borrowing currently owes (original pickup unless a settled swap
        moved a new item into the holder's hands), marks the holding
        returned and invalidates every pending ring containing ``tag``.
        """
        with self._lock:
            if not isinstance(presented_item_id, str) or not presented_item_id.strip():
                return {"ok": False, "reason": p.MISSING_ITEM_ID}
            presented_item_id = presented_item_id.strip()

            holding = self._state["holdings"].get(tag)
            if holding is None:
                if self.issuer is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD}
                rec = self.issuer.get_record(tag)
                if rec is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD}
                original_item = rec["borrow_event"].get("instrument_id")
                category = self._catalog_category(original_item)
                holding = {
                    "tag": tag,
                    "week": int(rec.get("week", self.clock.week)),
                    "item_id": original_item,
                    "category": category,
                    "origin": "borrow",
                    "original_item_id": original_item,
                    "original_category": category,
                    "status": "HELD",
                    "last_deal_id": None,
                    "returned_at": None,
                    "updated_at": self.clock.now(),
                }
                self._state["holdings"][tag] = holding

            if holding.get("status") == "RETURNED":
                return {"ok": False, "reason": p.ALREADY_RETURNED}

            current_due = holding["item_id"]
            original_item = holding.get("original_item_id", current_due)
            if presented_item_id != current_due:
                return {
                    "ok": False,
                    "reason": p.WRONG_RETURN_ITEM,
                    "expected_item_id": current_due,
                    "presented_item_id": presented_item_id,
                    "original_item_id": original_item,
                    "swap_deal_id": holding.get("last_deal_id"),
                }

            # Accepted: close the exchange holding and kill pending rings.
            holding["status"] = "RETURNED"
            holding["returned_at"] = self.clock.now()
            holding["return_locker"] = locker_id
            holding["return_item_id"] = presented_item_id

            invalidated: List[Dict[str, Any]] = []
            for plan in self._state["plans"].values():
                if plan.get("status") == PLAN_PENDING and any(
                        m["tag"] == tag for m in plan["members"]):
                    summary = self._invalidate_plan_locked(
                        plan["plan_id"], "returned", by_tag=tag, locker_id=locker_id,
                    )
                    if summary:
                        invalidated.append(summary)

            # This borrowing's own current intent can never match again.
            intent = self._current_intent(tag)
            if intent is not None and intent["status"] in (I_ACTIVE, I_PENDING):
                intent["status"] = I_RETURNED
                intent["ring_id"] = None
                intent["updated_at"] = self.clock.now()

            self._persist()
            self._record_event(
                "RETURN_ACCEPTED", tag=tag, locker_id=locker_id,
                instrument_id=presented_item_id,
                original_instrument_id=original_item,
                swap_deal_id=holding.get("last_deal_id"),
                invalidated_plans=[s["plan_id"] for s in invalidated],
            )
            return {
                "ok": True,
                "accepted_item_id": presented_item_id,
                "current_due_item_id": current_due,
                "original_item_id": original_item,
                "swap_deal_id": holding.get("last_deal_id"),
                "invalidated_plans": invalidated,
            }

    # ------------------------------------------------------- recall integration
    def apply_recall_marker(self, item_id: str, recall_id: str,
                            reason: str) -> Dict[str, Any]:
        """Mark a registered item as recalled and kill rings containing it.

        A pending ring is invalidated if the recalled physical item appears as
        any member's give *or* receive item (the ring transfers that exact
        physical object).  The existing cascade frees every other participant's
        PENDING intent back to ACTIVE so they can re-register/match.  The
        catalog data marker is the blocking point for new intents and matches;
        this method never calls back into the recall service (lock ordering).
        """
        with self._lock:
            cat = self._state["catalog"].get(item_id)
            marker = False
            if cat is not None:
                cat["recall_id"] = recall_id
                cat["recall_reason"] = reason
                cat["recalled_at"] = self.clock.now()
                marker = True

            invalidated: List[Dict[str, Any]] = []
            for plan in self._state["plans"].values():
                if plan.get("status") != PLAN_PENDING:
                    continue
                contains = any(
                    m.get("give_item_id") == item_id
                    or m.get("receive_item_id") == item_id
                    for m in plan["members"]
                )
                if contains:
                    summary = self._invalidate_plan_locked(
                        plan["plan_id"], "recall",
                    )
                    if summary:
                        summary["recall_id"] = recall_id
                        summary["item_id"] = item_id
                        invalidated.append(summary)

            # An ACTIVE intent currently offering the recalled item can never
            # match while the marker is set (the match filter skips it); leave
            # its status untouched so the holder's history is not rewritten and
            # the return/replacement path can close or retire it exactly once.
            self._persist()
            self._record_event(
                "RECALL_MARKED", recall_id=recall_id, item_id=item_id,
                reason=reason, catalog_marker=marker,
                invalidated_plans=[s["plan_id"] for s in invalidated],
                freed_intent_ids=[
                    iid for s in invalidated for iid in s.get("freed_intent_ids", [])
                ],
            )
            return {"ok": True, "marker": marker,
                    "invalidated_plans": invalidated}

    def clear_recall_marker(self, item_id: str, recall_id: str) -> Dict[str, Any]:
        """Clear the recall marker when repair is confirmed (idempotent-ish).

        A stale/late repair for a different recall id never clears the marker
        of a newer open case.
        """
        with self._lock:
            cat = self._state["catalog"].get(item_id)
            cleared = False
            if cat is not None and cat.get("recall_id") == recall_id:
                cat.pop("recall_id", None)
                cat.pop("recall_reason", None)
                cat.pop("recalled_at", None)
                cleared = True
                self._persist()
                self._record_event("RECALL_MARKER_CLEARED", recall_id=recall_id,
                                   item_id=item_id)
            return {"ok": True, "cleared": cleared, "item_id": item_id}

    def current_due_item(self, tag: str) -> Dict[str, Any]:
        """Return the physical item this borrowing currently owes.

        Prefers the exchange holding (created at intent registration or
        lazily from the Issuer ledger) so settled swaps and recall
        replacements are honoured by the actually received item.
        """
        with self._lock:
            holding = self._state["holdings"].get(tag)
            if holding is not None:
                return {
                    "ok": True,
                    "item_id": holding.get("item_id"),
                    "category": holding.get("category"),
                    "status": holding.get("status"),
                    "original_item_id": holding.get("original_item_id"),
                    "last_deal_id": holding.get("last_deal_id"),
                }
            if self.issuer is not None:
                rec = self.issuer.get_record(tag)
                if rec is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD}
                item_id = rec["borrow_event"].get("instrument_id")
                return {"ok": True, "item_id": item_id,
                        "category": self._catalog_category(item_id),
                        "status": rec.get("state"),
                        "original_item_id": item_id}
            return {"ok": False, "reason": p.NO_BORROW_RECORD}

    def get_holding(self, tag: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            h = self._state["holdings"].get(tag)
            return copy.deepcopy(h) if h is not None else None

    def tag_history(self, tag: str) -> List[Dict[str, Any]]:
        """Settled-swap history for one anonymous tag (student projection)."""
        out: List[Dict[str, Any]] = []
        with self._lock:
            for plan in self._state["plans"].values():
                if plan.get("status") != PLAN_SETTLED:
                    continue
                settlement = plan.get("settlement") or {}
                for tr in settlement.get("transfers", []):
                    if tr.get("tag") == tag:
                        out.append({
                            "action": "SWAP_SETTLED",
                            "at": plan.get("settled_at"),
                            "deal_id": plan.get("deal_id"),
                            "plan_id": plan.get("plan_id"),
                            "given_item_id": tr.get("given_item_id"),
                            "received_item_id": tr.get("received_item_id"),
                        })
        return out

    def apply_recall_replacement(self, tag: str, old_item_id: str,
                                 new_item_id: str, recall_id: str,
                                 category: Optional[str] = None) -> Dict[str, Any]:
        """Move a borrowing's due item to the recall replacement.

        The original pickup id and every settled-swap deal remain in the
        holding/plan history; only the current due pointer moves.  The tag's
        live intent offering the recalled item is retired as RECALLED so the
        student can register an intent for the new item under the existing
        rules.  No RETURN event / receipt / money movement is created here.
        """
        with self._lock:
            holding = self._state["holdings"].get(tag)
            if holding is None:
                # A plain pilot borrow (walk-in / reserved pickup) may never
                # have created an exchange holding; materialise it from the
                # immutable Issuer anonymous ledger exactly like accept_return
                # and intent registration do.
                if self.issuer is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD}
                rec = self.issuer.get_record(tag)
                if rec is None:
                    return {"ok": False, "reason": p.NO_BORROW_RECORD}
                original_item = rec["borrow_event"].get("instrument_id")
                original_category = self._catalog_category(original_item)
                holding = {
                    "tag": tag,
                    "week": int(rec.get("week", self.clock.week)),
                    "item_id": original_item,
                    "category": original_category,
                    "origin": "borrow",
                    "original_item_id": original_item,
                    "original_category": original_category,
                    "status": "HELD",
                    "last_deal_id": None,
                    "returned_at": None,
                    "updated_at": self.clock.now(),
                }
                self._state["holdings"][tag] = holding
            if holding.get("status") != "HELD" or holding.get("item_id") != old_item_id:
                return {"ok": False, "reason": p.RECALL_ITEM_NOT_CURRENT_DUE,
                        "expected_item_id": holding.get("item_id"),
                        "presented_item_id": old_item_id,
                        "holding_status": holding.get("status")}

            now = self.clock.now()
            chain = holding.setdefault("due_chain", [])
            chain.append({
                "at": now, "kind": "recall_replacement", "recall_id": recall_id,
                "from_item_id": old_item_id, "to_item_id": new_item_id,
            })
            holding["item_id"] = new_item_id
            holding["category"] = category or self._catalog_category(new_item_id) \
                or holding.get("category")
            holding["origin"] = "recall_replacement"
            holding["last_recall_id"] = recall_id
            holding["status"] = "HELD"
            holding["updated_at"] = now

            retired_intent_id: Optional[str] = None
            intent = self._current_intent(tag)
            if intent is not None and intent.get("offer_item_id") == old_item_id \
                    and intent["status"] in (I_ACTIVE, I_PENDING):
                if intent["status"] == I_PENDING and intent.get("ring_id"):
                    self._invalidate_plan_locked(
                        intent["ring_id"], "recall_replacement", by_tag=tag,
                    )
                intent["status"] = I_RECALLED
                intent["ring_id"] = None
                intent["updated_at"] = now
                retired_intent_id = intent["intent_id"]

            self._persist()
            self._record_event(
                "RECALL_REPLACEMENT_APPLIED", recall_id=recall_id, tag=tag,
                old_item_id=old_item_id, new_item_id=new_item_id,
                retired_intent_id=retired_intent_id,
            )
            return {"ok": True, "tag": tag, "old_item_id": old_item_id,
                    "new_item_id": new_item_id,
                    "original_item_id": holding.get("original_item_id"),
                    "retired_intent_id": retired_intent_id}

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
            invalidated: List[Dict[str, Any]] = []
            for plan in list(self._state["plans"].values()):
                if (plan.get("status") == PLAN_PENDING
                        and int(plan.get("week", new_week)) < new_week):
                    summary = self._invalidate_plan_locked(
                        plan["plan_id"], "week_end",
                    )
                    if summary:
                        invalidated.append(summary)

            expired: List[str] = []
            for intent_id, intent in self._state["intents"].items():
                if int(intent["week"]) < new_week and intent["status"] in (I_ACTIVE, I_PENDING):
                    intent["status"] = I_EXPIRED
                    intent["ring_id"] = None
                    intent["updated_at"] = self.clock.now()
                    expired.append(intent_id)
            self._persist()
            self._record_event(
                "WEEK_ROLLOVER", week=new_week,
                invalidated_plans=[s["plan_id"] for s in invalidated],
                expired_intents=expired,
            )
            return {
                "ok": True, "week": new_week,
                "invalidated_plans": invalidated,
                "expired_intent_ids": expired,
            }

    # ----------------------------------------------------------- query views
    def _backend_plan_view(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "plan_id": plan["plan_id"],
            "match_id": plan["match_id"],
            "week": plan["week"],
            "status": plan["status"],
            "cycle_size": plan["cycle_size"],
            "created_at": plan["created_at"],
            "invalid_reason": plan.get("invalid_reason"),
            "invalidated_at": plan.get("invalidated_at"),
            "settled_at": plan.get("settled_at"),
            "deal_id": plan.get("deal_id"),
            "confirmed_count": sum(1 for m in plan["members"] if m["confirmed"]),
            "total": len(plan["members"]),
            "members": [dict(m) for m in plan["members"]],
            "settlement": dict(plan["settlement"]) if plan.get("settlement") else None,
        }

    def participant_plan_view(self, plan: Dict[str, Any], tag: str) -> Optional[Dict[str, Any]]:
        member = next((m for m in plan["members"] if m["tag"] == tag), None)
        if member is None:
            return None
        return {
            "plan_id": plan["plan_id"],
            "match_id": plan["match_id"],
            "week": plan["week"],
            "status": plan["status"],
            "cycle_size": plan["cycle_size"],
            "invalid_reason": plan.get("invalid_reason"),
            "settled_at": plan.get("settled_at"),
            "deal_id": plan.get("deal_id"),
            "my_confirmation": {
                "confirmed": bool(member["confirmed"]),
                "at": member.get("confirmed_at"),
            },
            "confirmation_progress": {
                "confirmed": sum(1 for m in plan["members"] if m["confirmed"]),
                "total": len(plan["members"]),
            },
            "give": {
                "instrument_id": member["give_item_id"],
                "category": member["give_category"],
            },
            "receive": {
                "instrument_id": member["receive_item_id"],
                "category": member["receive_category"],
            },
        }

    def my_view(self, credential: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, False)
            if err is not None:
                return err
            tag = cred["tag"]
            current = None
            intent = self._current_intent(tag)
            if intent is not None and intent["status"] in (I_ACTIVE, I_PENDING):
                current = self._student_intent_view(intent)
            plans = []
            for plan in self._state["plans"].values():
                if any(m["tag"] == tag for m in plan["members"]):
                    view = self.participant_plan_view(plan, tag)
                    if view is not None:
                        plans.append(view)
            return {"ok": True, "current_intent": current, "plans": plans}

    def get_plan(self, credential: Dict[str, Any], plan_id: str) -> Dict[str, Any]:
        with self._lock:
            cred, err = self._auth_credential(credential, False)
            if err is not None:
                return err
            tag = cred["tag"]
            plan = self._state["plans"].get(plan_id)
            if plan is None:
                return {"ok": False, "reason": p.UNKNOWN_PLAN, "plan_id": plan_id}
            view = self.participant_plan_view(plan, tag)
            if view is None:
                return {"ok": False, "reason": p.NOT_A_PARTICIPANT, "plan_id": plan_id}
            return {"ok": True, "plan": view}

    def admin_snapshot(self) -> Dict[str, Any]:
        """School-operator view (trusted side): full tag-keyed coordination state."""
        with self._lock:
            return {
                "ok": True,
                "week": int(self.clock.week),
                "seq": int(self._state["seq"]),
                "catalog": copy.deepcopy(self._state["catalog"]),
                "intents": copy.deepcopy(self._state["intents"]),
                "plans": copy.deepcopy(self._state["plans"]),
                "holdings": copy.deepcopy(self._state["holdings"]),
                "tag_intent": copy.deepcopy(self._state["tag_intent"]),
                "enabled_lockers": list(self._state["enabled_lockers"]),
            }

    # ------------------------------------------------------- unified entry
    def call(self, request: Any) -> Dict[str, Any]:
        """HTTP-isomorphic backend entry: ``{"op": ..., "request_id": ...}``.

        See ``docs/EXCHANGE.md`` for the full request/response catalogue.
        """
        if not isinstance(request, dict):
            return {"ok": False, "reason": p.BAD_REQUEST}
        op = request.get("op")
        rid = request.get("request_id")
        try:
            if op == "register_catalog":
                return self.register_catalog(request.get("items", []), rid)
            if op == "register_intent":
                return self.register_intent(
                    request.get("credential"),
                    request.get("want_categories", []), rid,
                )
            if op == "withdraw_intent":
                return self.withdraw_intent(request.get("credential"), rid)
            if op == "reregister_intent":
                return self.reregister_intent(
                    request.get("credential"),
                    request.get("want_categories", []), rid,
                )
            if op == "confirm_plan":
                return self.confirm_plan(
                    request.get("credential"), request.get("plan_id"), rid,
                )
            if op == "match":
                return self.match(request.get("intent_ids", []), rid)
            if op == "rollover_week":
                return self.rollover_week(rid, request.get("week"))
            if op == "my_view":
                return self.my_view(request.get("credential"))
            if op == "get_plan":
                return self.get_plan(request.get("credential"), request.get("plan_id"))
            if op == "admin_snapshot":
                return self.admin_snapshot()
            if op == "set_library_enabled":
                return self.set_library_enabled(
                    request.get("locker_id"), bool(request.get("enabled", True)),
                )
            return {"ok": False, "reason": p.EXCHANGE_UNKNOWN_OP, "op": op}
        except Exception as exc:  # the entry must always return a result dict
            return {
                "ok": False,
                "reason": "EXCHANGE_INTERNAL_ERROR",
                "detail": f"{type(exc).__name__}: {exc}",
            }
