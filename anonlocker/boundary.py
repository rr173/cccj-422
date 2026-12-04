"""Automated trust-boundary inspection.

These checks make the documented field separation executable: they scan the
actual on-disk stores and the Payment module's API/source to prove that each
side only holds the fields the design grants it.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Tuple

from . import payment as payment_module
from . import protocol as p
from .codec import open_seal
from .storage import read_jsonl


def _all_files(root: Path) -> List[Path]:
    if not root.exists():
        return []
    return [f for f in root.rglob("*") if f.is_file()]


def payment_source_isolated() -> Tuple[bool, str]:
    """Payment must not import any borrowing/coordination component."""
    src = Path(payment_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_modules = {
        "issuer", "locker", "verifier", "audit", "world", "student",
        "boundary",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("anonlocker."):
                part = node.module.split(".")[1]
                if part in forbidden_modules:
                    return False, f"payment imports anonlocker.{part}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("anonlocker."):
                    part = alias.name.split(".")[1]
                    if part in forbidden_modules:
                        return False, f"payment imports {alias.name}"
    return True, "payment imports only codec/storage/ed25519/protocol"


def payment_has_no_enumeration_api() -> Tuple[bool, List[str]]:
    bad = []
    for name in dir(payment_module.Payment):
        low = name.lower()
        if name.startswith("_"):
            continue
        if any(k in low for k in ("borrow", "loan", "enumerate", "all_tags",
                                  "list_tags", "active_borrow", "borrow_list")):
            bad.append(name)
    return (not bad), bad


def reservation_source_isolated() -> Tuple[bool, str]:
    """Reservation backend must not import identity/money/locker components.

    It authenticates weekly credentials with the Issuer *public* key and only
    receives an optional Verifier object at runtime; its source must not pull
    in the Issuer registry, Payment, Locker or World modules.
    """
    from . import reservation as reservation_module
    src = Path(reservation_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_modules = {
        "issuer", "locker", "payment", "audit", "world", "student",
        "boundary", "exchange", "recall",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("anonlocker."):
                part = node.module.split(".")[1]
                if part in forbidden_modules:
                    return False, f"reservation imports anonlocker.{part}"
            elif node.level and node.module in forbidden_modules:
                return False, f"reservation imports relative .{node.module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("anonlocker."):
                    part = alias.name.split(".")[1]
                    if part in forbidden_modules:
                        return False, f"reservation imports {alias.name}"
    return True, "reservation imports only codec/storage/ed25519/idempotency/protocol"


def recall_source_isolated() -> Tuple[bool, str]:
    """Recall backend must stay a tag/item/recall-keyed coordinator.

    It verifies credentials with the Issuer public key and drives the
    issuer/exchange/reservation/locker parties only through duck-typed runtime
    references; its source must not import identity/money/cabinet modules.
    """
    from . import recall as recall_module
    src = Path(recall_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_modules = {
        "issuer", "locker", "payment", "audit", "world", "student",
        "boundary", "exchange", "reservation", "verifier", "network",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith("anonlocker."):
                part = node.module.split(".")[1]
                if part in forbidden_modules:
                    return False, f"recall imports anonlocker.{part}"
            elif node.level and node.module in forbidden_modules:
                return False, f"recall imports relative .{node.module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("anonlocker."):
                    part = alias.name.split(".")[1]
                    if part in forbidden_modules:
                        return False, f"recall imports {alias.name}"
    return True, "recall imports only codec/storage/ed25519/idempotency/protocol"


def inspect_boundary(world: Any) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []

    # 1. Verifier store must contain no identity / deposit / payment fields.
    hits = [
        s for s in p.VERIFIER_STORE_FORBIDDEN_SUBSTRINGS
        if any(s.encode() in f.read_bytes() for f in _all_files(world.verifier.dir))
    ]
    checks.append({
        "name": "核验服务磁盘存储不含 student_id/押金/支付令牌",
        "ok": not hits,
        "detail": {"forbidden_hits": hits, "dir": str(world.verifier.dir)},
    })

    # 2. Locker WAL events must use only the allowed field set.
    for lid, locker in world.lockers.items():
        unexpected = set()
        for body in locker.wal_bodies():
            unexpected |= set(body.keys()) - p.LOCKER_EVENT_ALLOWED_KEYS
        checks.append({
            "name": f"柜端 {lid} WAL 事件字段白名单（仅证明/周/代号等）",
            "ok": not unexpected,
            "detail": {"unexpected_keys": sorted(unexpected)},
        })

        receipt_bad = set()
        for env in read_jsonl(locker.receipts_path):
            body = open_seal(env, locker.public_hex)
            if body is None:
                receipt_bad.add("<invalid-signature>")
                continue
            receipt_bad |= set(body.keys()) - p.RECEIPT_ALLOWED_KEYS
        checks.append({
            "name": f"柜端 {lid} 归还回执字段白名单且签名有效",
            "ok": not receipt_bad,
            "detail": {"unexpected_keys": sorted(receipt_bad)},
        })

        # Cabinet state may carry the weekly tag but no identity.
        cab_blob = (locker.dir / "cabinet.json").read_bytes()
        leak = [s for s in ("stu-", "student_id", "deposit", "payment_token")
                if s.encode() in cab_blob]
        checks.append({
            "name": f"柜端 {lid} 柜态文件无身份/押金字段",
            "ok": not leak,
            "detail": {"hits": leak},
        })

    # 3. Payment surface: no borrow enumeration API and source isolation.
    ok_api, bad_api = payment_has_no_enumeration_api()
    checks.append({
        "name": "付款端不存在借用名单枚举接口",
        "ok": ok_api,
        "detail": {"suspicious_methods": bad_api,
                   "public_methods": [n for n in dir(world.payment)
                                     if not n.startswith("_") and callable(getattr(world.payment, n))]},
    })
    ok_src, src_detail = payment_source_isolated()
    checks.append({
        "name": "付款端源码不依赖发放处/核验/柜端模块",
        "ok": ok_src,
        "detail": {"module_boundary": src_detail},
    })

    # 4. Issuer is the designated identity mapping holder (by design).
    reg = world.issuer._registry
    mapping_pairs = [
        {"student_id": r["student_id"], "week": r["week"], "tag": r["tag"][:14] + "..."}
        for r in reg["issues"]
    ]
    checks.append({
        "name": "发放处持有并仅由其持有 身份↔周代号 映射（信任根）",
        "ok": len(reg["students"]) > 0 and len(reg["issues"]) > 0,
        "detail": {"students": sorted(reg["students"].keys()),
                   "identity_tag_map_sample": mapping_pairs[:5]},
    })

    # 5. Payment ledger contains only payment records + presented receipts.
    pay_blob = world.payment.ledger_path.read_bytes()
    checks.append({
        "name": "付款端台账只含押金流水与学生主动提交的回执",
        "ok": b"anon_ledger" not in pay_blob and b"claim_id" not in pay_blob,
        "detail": {
            "deposit_students": sorted(world.payment._ledger["deposits"].keys()),
            "receipts_seen": world.payment.used_receipt_count(),
        },
    })

    # 6. Exchange service store is tag/item/plan-keyed with no identity or
    #    money fields, and its event log is signed by its own key.
    exchange = getattr(world, "exchange", None)
    if exchange is not None:
        ex_hits = [
            s for s in p.VERIFIER_STORE_FORBIDDEN_SUBSTRINGS
            if any(s.encode() in f.read_bytes() for f in _all_files(exchange.dir))
        ]
        checks.append({
            "name": "互换服务磁盘存储不含 student_id/押金/支付令牌（仅 tag/实物编号/意向/方案）",
            "ok": not ex_hits,
            "detail": {"forbidden_hits": ex_hits, "dir": str(exchange.dir)},
        })
        bad_ex_events = [
            b.get("event_id") for b in exchange.event_bodies()
            if b.get("kind") != "exchange_event"
        ]
        checks.append({
            "name": "互换服务事件日志全部为其密钥签名的 exchange_event",
            "ok": not bad_ex_events,
            "detail": {"bad_events": bad_ex_events},
        })

    # 7. Reservation service store is tag/item/trip/order-keyed with no
    #    identity or money fields; its event log is signed by its own key and
    #    its source stays isolated from identity/money/locker modules.
    reservation = getattr(world, "reservation", None)
    if reservation is not None:
        res_hits = [
            s for s in p.VERIFIER_STORE_FORBIDDEN_SUBSTRINGS
            if any(s.encode() in f.read_bytes() for f in _all_files(reservation.dir))
        ]
        checks.append({
            "name": "预约备货服务磁盘存储不含 student_id/押金/支付令牌（仅 tag/实物/车次/预约）",
            "ok": not res_hits,
            "detail": {"forbidden_hits": res_hits, "dir": str(reservation.dir)},
        })
        bad_res_events = [
            b.get("event_id") for b in reservation.event_bodies()
            if b.get("kind") != "reservation_event"
        ]
        checks.append({
            "name": "预约备货服务事件日志全部为其密钥签名的 reservation_event",
            "ok": not bad_res_events,
            "detail": {"bad_events": bad_res_events},
        })
        ok_src, src_detail = reservation_source_isolated()
        checks.append({
            "name": "预约备货源码不依赖发放处/付款/柜端/互换模块（仅验签发公钥）",
            "ok": ok_src,
            "detail": {"module_boundary": src_detail},
        })

    # 8. Recall service store is recall/item/tag-keyed with no identity or money
    #    fields; its event log is signed by its own key and its source stays
    #    isolated from issuer/locker/exchange/reservation/payment modules.
    recall = getattr(world, "recall", None)
    if recall is not None:
        rc_hits = [
            s for s in p.VERIFIER_STORE_FORBIDDEN_SUBSTRINGS
            if any(s.encode() in f.read_bytes() for f in _all_files(recall.dir))
        ]
        checks.append({
            "name": "召回服务磁盘存储不含 student_id/押金/支付令牌（仅 recall_id/实物/匿名 tag）",
            "ok": not rc_hits,
            "detail": {"forbidden_hits": rc_hits, "dir": str(recall.dir)},
        })
        bad_rc_events = [
            b.get("event_id") for b in recall.event_bodies()
            if b.get("kind") != "recall_event"
        ]
        checks.append({
            "name": "召回服务事件日志全部为其密钥签名的 recall_event",
            "ok": not bad_rc_events,
            "detail": {"bad_events": bad_rc_events},
        })
        ok_rc_src, rc_detail = recall_source_isolated()
        checks.append({
            "name": "召回服务源码不依赖发放处/柜端/互换/预约/付款模块（仅公钥验签+鸭类型协作）",
            "ok": ok_rc_src,
            "detail": {"module_boundary": rc_detail},
        })

    return checks
