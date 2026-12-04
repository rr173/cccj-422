#!/usr/bin/env python3
"""社区学校匿名借用小乐器 —— 按实物编号召回端到端演示（分章独立世界，可复跑）。

运行：  python3 run_recall_demo.py
仅使用 Python 标准库。每一章在临时目录构建一个**同时启用互换与预约的两柜**
完整世界（独立密钥与状态目录），按时间顺序演示题目全部要点；全部检查通过时
退出码 0 并打印成功标记。

后端调用入口
------------
* 召回案件统一后端入口 ``RecallService.call({"op": ..., "request_id": ...})``
  （与 HTTP+JSON 同构；写操作带客户端 ``request_id``，同号同内容重放返回原
  结果，同号改内容拒绝）。op 目录：register_recall / complete_repair /
  replace_issue / student_query / get_case / list_cases / board /
  admin_snapshot / reconcile。
* 柜端换发走 ``Locker.recall_replace(credential, issuer, presented_item_id,
  request_id=...)``：核对当前应还且正在召回的编号 → 同品类、本柜实有、取走后
  仍能兑现全部有效预约的字典序最小件 → 写签名 RECALL_REPLACE WAL；不 claim、
  不出回执、不动押金。
* 学生钱包 ``Student.recall_query / recall_replace_at / complete_recall_repair``
  自动带本人凭据；查询只验 Issuer 签名，跨周/被吊销仍可用。
"""

from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import inspect_boundary, recall_source_isolated  # noqa: E402
from anonlocker.codec import open_seal  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402

SUCCESS_MARK = "召回演示全部检查通过"


class Reporter:
    def __init__(self) -> None:
        self.failures = []
        self.checks = 0
        self._n = 0

    def rid(self, prefix: str = "req") -> str:
        self._n += 1
        return f"{prefix}-{self._n:04d}"

    def section(self, title: str) -> None:
        print("\n" + "=" * 88)
        print(f"  {title}")
        print("=" * 88)

    def say(self, text: str = "") -> None:
        print(text)

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        self.checks += 1
        mark = "✅ PASS" if condition else "❌ FAIL"
        line = f"[{mark}] {name}"
        if not condition and detail:
            line += f"  -> {detail}"
        print(line)
        if not condition:
            self.failures.append((name, detail))


def build_chapter() -> Dict[str, Any]:
    root = Path(tempfile.mkdtemp(prefix="anonlocker_recall_demo_"))
    w = build_world(root)
    res = w.enable_reservation([p.LOCKER_A, p.LOCKER_B])
    w.enable_exchange([p.LOCKER_A, p.LOCKER_B])
    return {
        "root": root, "w": w, "res": res, "ex": w.exchange, "rc": w.recall,
        "A": w.lockers[p.LOCKER_A], "B": w.lockers[p.LOCKER_B],
    }


def make_student(ch: Dict[str, Any], sid: str) -> Tuple[Student, dict]:
    w = ch["w"]
    s = Student(sid, w, name=sid)
    pay = s.pay_deposit(100)
    assert pay.get("ok"), pay
    issued = s.fetch_weekly_credential()
    assert issued.get("ok"), issued
    return s, issued["credential"]


def tag_of(w: Any, cred: dict) -> str:
    return open_seal(cred, w.issuer_key.public_hex)["tag"]


def register_books(ch: Dict[str, Any], rows: list, rid: str) -> None:
    ch["res"].register_inventory(rows, request_id=rid)
    ch["ex"].register_catalog(
        [{"instrument_id": r["instrument_id"], "category": r["category"]} for r in rows],
        request_id=rid + "-cat",
    )


# ---------------------------------------------------------------------------
# 第 1 章：按编号+原因登记召回；三种去向（待检柜 / 车次目的柜 / 待收回）
# ---------------------------------------------------------------------------

def chapter_dispositions(rep: Reporter) -> None:
    rep.section("第 1 章 登记召回：在柜→待检柜，在途→已发车次+目的柜，已发→待收回")
    ch = build_chapter()
    w, rc, res, A = ch["w"], ch["rc"], ch["res"], ch["A"]
    rep.say(f"  世界目录：{ch['root']}（两柜同时启用互换与预约）")

    register_books(ch, [
        {"instrument_id": "D-01-TRN", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "D-10-STU", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "D-20-CAB", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch1-inv")
    res.register_trip(
        {"trip_id": "T-D1", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 1, "arrive_slot": 2, "capacity": 1},
        request_id="ch1-trip")

    tu, cu = make_student(ch, "demo-小途")
    bk = tu.reserve_instrument(p.LOCKER_B, "violin", 3, "ch1-book-transit", cu)
    rep.check("小途预约 B 柜小提琴，规划字典序最小的 D-01-TRN 经 T-D1 备货",
              bk["ok"] and bk["preparation"]["assigned_item_id"] == "D-01-TRN", str(bk)[:200])
    res.advance_slots(1, "ch1-adv1")
    dep = res.depart_trip("T-D1", request_id="ch1-dep")
    rep.check("T-D1 发车，D-01-TRN 进入在途（固定清单保留实物与收货要求）",
              dep["ok"] and dep["manifest"] == ["D-01-TRN"], str(dep)[:200])

    # 1) 在柜件先召回：立即进入 A 柜待检。
    rc_cab = rc.call({"op": "register_recall", "request_id": "ch1-rc-cab",
                       "item_id": "D-20-CAB", "reason": "琴头开裂"})
    rep.check("校方可按编号+原因登记召回 D-20-CAB", rc_cab["ok"], str(rc_cab)[:200])
    v_cab = rc_cab["recall"]
    rep.check("在柜件下一步处置=A 柜待检（RECALL_INSPECT，退出可用库存）",
              v_cab["phase"] == "INSPECT_PENDING"
              and v_cab["disposition"]["kind"] == "INSPECTION_CABINET"
              and v_cab["disposition"]["locker_id"] == p.LOCKER_A
              and res.admin_snapshot()["items"]["D-20-CAB"]["state"] == "RECALL_INSPECT",
              str(v_cab["disposition"]))

    # 2) 学生在召回后现场领用：D-20-CAB 已隔离、D-01-TRN 在途，领到 D-10-STU。
    ning, cn = make_student(ch, "demo-小宁")
    bn = ning.walkin_borrow_at(A, category="violin", credential=cn)
    rep.check("召回件退出现场领用：小宁在 A 柜领到仍可用的 D-10-STU",
              bn["ok"] and bn["instrument_id"] == "D-10-STU", str(bn)[:200])

    rc_stu = rc.call({"op": "register_recall", "request_id": "ch1-rc-stu",
                       "item_id": "D-10-STU", "reason": "音柱脱落"})
    v_stu = rc_stu["recall"]
    rep.check("已发给学生的 D-10-STU 下一步=待收回，看板只显示匿名 tag/周次",
              v_stu["disposition"]["kind"] == "STUDENT_RETURN"
              and v_stu["disposition"]["tag"] == tag_of(w, cn)
              and "待收回" in v_stu["disposition"]["label"], str(v_stu["disposition"]))
    qn = ning.recall_query(cn)
    rep.check("小宁凭本人原凭据查询：当前手上确有召回件及原因（匿名边界内只见自己）",
              qn["ok"] and qn["has_recalled_item_in_hand"]
              and qn["recalls"][0]["reason"] == "音柱脱落"
              and qn["recalls"][0]["item_id"] == "D-10-STU", str(qn)[:300])

    # 3) 在途件召回：显示已发车次与目的柜。
    rc_trn = rc.call({"op": "register_recall", "request_id": "ch1-rc-trn",
                       "item_id": "D-01-TRN", "reason": "运送前发现弦轴故障"})
    v_trn = rc_trn["recall"]
    rep.check("在途件下一步=车次 T-D1 + 目的柜 B（清单与收货要求不变）",
              v_trn["disposition"]["kind"] == "IN_TRANSIT"
              and v_trn["disposition"]["trip_id"] == "T-D1"
              and v_trn["disposition"]["destination"] == p.LOCKER_B
              and res.admin_snapshot()["items"]["D-01-TRN"]["state"] == "IN_TRANSIT",
              str(v_trn["disposition"]))

    board = rc.board()
    rep.check("柜员召回看板汇总：待检 1 / 在途 1 / 待收回 1",
              board["counts"]["cabinet_pending_inspection"] == 1
              and board["counts"]["in_transit"] == 1
              and board["counts"]["awaiting_student_return"] == 1
              and board["counts"]["open"] == 3, str(board["counts"]))
    other, co = make_student(ch, "demo-小安")
    qo = other.recall_query(co)
    rep.check("其他学生用自己的凭据查询看不到小宁的召回案（逐人私有投影）",
              qo["ok"] and not qo["recalls"] and not qo["has_recalled_item_in_hand"])

    # 幂等与同号改内容拒绝。
    replay = rc.call({"op": "register_recall", "request_id": "ch1-rc-cab",
                       "item_id": "D-20-CAB", "reason": "琴头开裂"})
    rep.check("召回登记响应丢失后同请求号同内容重放 → 原召回编号 replayed",
              replay.get("replayed") is True
              and replay["recall_id"] == rc_cab["recall_id"])
    conflict = rc.call({"op": "register_recall", "request_id": "ch1-rc-cab",
                         "item_id": "D-20-CAB", "reason": "换成别的原因"})
    rep.check("同请求号变更内容 → REQUEST_ID_CONFLICT",
              conflict["reason"] == p.REQUEST_ID_CONFLICT)
    dup = rc.call({"op": "register_recall", "request_id": rep.rid("dup"),
                    "item_id": "D-20-CAB", "reason": "重复立案"})
    rep.check("同一实物已有开放召回案 → RECALL_OPEN_EXISTS 并回指原编号",
              dup["reason"] == p.RECALL_OPEN_EXISTS
              and dup["recall_id"] == rc_cab["recall_id"])
    return ch


# ---------------------------------------------------------------------------
# 第 2 章：未发车清单/预约保护调整；待确认互换失效与他人再报名；现场门拦截
# ---------------------------------------------------------------------------

def chapter_cascade(rep: Reporter) -> None:
    rep.section("第 2 章 召回联动：清单/预约按接单顺序保护，待确认互换失效，他人可再报名")
    ch = build_chapter()
    w, rc, res, ex, A, B = (ch["w"], ch["rc"], ch["res"], ch["ex"], ch["A"], ch["B"])

    # 先登记并借出互换环所需实物（分批登记，保证现场领用拿到指定编号）。
    register_books(ch, [
        {"instrument_id": "X-SWAP", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch2-x")
    alice, ca = make_student(ch, "ch2-alice")
    ba = alice.walkin_borrow_at(A, "violin", ca)
    rep.check("小艾在 A 柜领到 X-SWAP（拟参加二人互换）",
              ba["ok"] and ba["instrument_id"] == "X-SWAP", str(ba)[:200])

    register_books(ch, [
        {"instrument_id": "Y-FLUTE", "category": "flute", "locker_id": p.LOCKER_B},
    ], "ch2-y")
    bob, cb = make_student(ch, "ch2-bob")
    bb = bob.walkin_borrow_at(B, "flute", cb)
    rep.check("小博在 B 柜领到 Y-FLUTE（长笛）",
              bb["ok"] and bb["instrument_id"] == "Y-FLUTE", str(bb)[:200])

    ia = alice.register_exchange_intent(["flute"], "ch2-int-a", ca)
    ib = bob.register_exchange_intent(["violin"], "ch2-int-b", cb)
    rep.check("两人分别凭原凭据登记互换意向（以实际手上实物报名）",
              ia["ok"] and ib["ok"], str(ia)[:200])
    match = ex.call({"op": "match", "request_id": "ch2-match1",
                      "intent_ids": [ia["intent"]["intent_id"], ib["intent"]["intent_id"]]})
    rep.check("撮合出含 X-SWAP 的二人待确认环",
              match["ok"] and len(match["rings"]) == 1
              and match["rings"][0]["cycle_size"] == 2, str(match)[:300])
    plan1 = match["rings"][0]["plan_id"]

    # 预约保护场景的库存与车次（P-1 是将被召回、且在未发车清单上的件；
    # 只有 P-1/P-2 两件，保证召回后晚单无法与早单共同兑现）。
    register_books(ch, [
        {"instrument_id": "P-1", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "P-2", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch2-p")
    res.register_trip(
        {"trip_id": "T-PROT", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 1, "arrive_slot": 2, "capacity": 2},
        request_id="ch2-trip-p")
    k1, ck1 = make_student(ch, "ch2-保一")
    k2, ck2 = make_student(ch, "ch2-保二")
    b1 = k1.reserve_instrument(p.LOCKER_B, "violin", 4, "ch2-book-1", ck1)
    b2 = k2.reserve_instrument(p.LOCKER_B, "violin", 4, "ch2-book-2", ck2)
    rep.check("两单按接单顺序占 T-PROT 两个车位：P-1、P-2",
              b1["ok"] and b2["ok"]
              and sorted(next(t for t in res.board()["trips"]
                              if t["trip_id"] == "T-PROT")["current_load"]) == ["P-1", "P-2"],
              str(b2)[:200])
    o1, o2 = b1["order"]["order_id"], b2["order"]["order_id"]

    # 召回互换环中的 X-SWAP → 待确认环失效，成员意向释放。
    rx = rc.call({"op": "register_recall", "request_id": "ch2-rc-x",
                   "item_id": "X-SWAP", "reason": "互换前发现故障"})
    rep.check("召回 X-SWAP：包含该件的待确认互换环失效（reason=recall）",
              rx["ok"]
              and rx["recall"]["invalidated_plans"][0]["plan_id"] == plan1
              and ex.admin_snapshot()["plans"][plan1]["status"] == "INVALID",
              str(rx)[:300])
    snap = ex.admin_snapshot()
    iaid = snap["tag_intent"][tag_of(w, ca)]
    ibid = snap["tag_intent"][tag_of(w, cb)]
    rep.check("环内其他参与人（小博）的待确认意向按现有规则释放回 ACTIVE",
              snap["intents"][ibid]["status"] == "ACTIVE"
              and snap["intents"][iaid]["status"] == "ACTIVE")

    # 召回在未发车清单上的 P-1 → 清单调整 + 接单顺序保护。
    rp = rc.call({"op": "register_recall", "request_id": "ch2-rc-p1",
                   "item_id": "P-1", "reason": "预约备货中发现故障"})
    rep.check("P-1 从未发车清单 T-PROT 移除（已发车清单规则不受影响）",
              rp["ok"]
              and rp["reservation"]["removed_from_trips"] == ["T-PROT"]
              and next(t for t in res.board()["trips"]
                       if t["trip_id"] == "T-PROT")["current_load"] == ["P-2"],
              str(rp)[:300])
    rsnap = res.admin_snapshot()
    rep.check("按接单顺序保护：早单 o1 改配 P-2 仍 ACTIVE；晚单 o2 无法共同兑现→UNFULFILLABLE 并告知",
              rsnap["orders"][o1]["status"] == "ACTIVE"
              and rsnap["orders"][o1]["assigned_item_id"] == "P-2"
              and rsnap["orders"][o2]["status"] == "UNFULFILLABLE"
              and rsnap["orders"][o2]["notice"] is not None,
              str(rsnap["orders"][o2])[:300])
    view2 = k2.my_reservations(ck2)
    own2 = [o for o in view2["orders"] if o["order_id"] == o2][0]
    rep.check("晚单学生在自己的预约视图看到无法兑现告知（不泄露他人信息）",
              own2["status"] == "UNFULFILLABLE" and bool(own2["notice"]))

    # 含召回件的旧意向再撮合被跳过；小博与新伙伴小晨用 Y-FLUTE/C-V 再成交。
    mblock = ex.call({"op": "match", "request_id": "ch2-match-blocked",
                       "intent_ids": [iaid, ibid]})
    rep.check("召回件 X-SWAP 的意向再入撮合被跳过（RECALL_ITEM_BLOCKED），本批无环",
              not mblock["rings"]
              and any(s["reason"] == p.RECALL_ITEM_BLOCKED for s in mblock["skipped"]),
              str(mblock["skipped"])[:300])

    register_books(ch, [
        {"instrument_id": "C-VIOLIN", "category": "violin", "locker_id": p.LOCKER_B},
    ], "ch2-c")
    chen, cc = make_student(ch, "ch2-chen")
    bc = chen.walkin_borrow_at(B, "violin", cc)
    rep.check("新伙伴小晨在 B 柜领到 C-VIOLIN",
              bc["ok"] and bc["instrument_id"] == "C-VIOLIN", str(bc)[:200])
    ic = chen.register_exchange_intent(["flute"], "ch2-int-c", cc)
    m2 = ex.call({"op": "match", "request_id": "ch2-match2",
                   "intent_ids": [ibid, ic["intent"]["intent_id"]]})
    rep.check("其他参与人按现有规则再报名并撮合出新二人环（小博 Y-FLUTE ↔ 小晨 C-VIOLIN）",
              m2["ok"] and len(m2["rings"]) == 1, str(m2)[:200])
    plan2 = m2["rings"][0]["plan_id"]
    cf1 = ex.call({"op": "confirm_plan", "request_id": "ch2-conf-bob",
                    "credential": cb, "plan_id": plan2})
    cf2 = ex.call({"op": "confirm_plan", "request_id": "ch2-conf-chen",
                    "credential": cc, "plan_id": plan2})
    rep.check("分环节确认，末份确认即换手成交（以实际换到手的 C-VIOLIN 为准）",
              cf1["ok"] and not cf1.get("settled") and cf2.get("settled") is True
              and ex.current_due_item(tag_of(w, cb))["item_id"] == "C-VIOLIN",
              str(cf2)[:200])

    # 现场领用门：召回+保护后 A 柜仅剩 P-2 在库，而 P-2 已被更早的有效预约 o1
    # 保住；取走 P-2 会使 o1 无法兑现 → 现场领用被拒（且发生在 Verifier claim 前，
    # 不消耗新学生凭据）。
    walk, cw = make_student(ch, "ch2-walkin")
    bw = walk.walkin_borrow_at(A, "violin", cw)
    claim_w = w.verifier.get_claim(tag_of(w, cw))
    rep.check("召回件退出后现场门仍守预约保护：唯一在库 P-2 被早单保住 → WALKIN_RESERVATION_CONFLICT",
              (not bw["ok"]) and bw["reason"] == p.WALKIN_RESERVATION_CONFLICT
              and bw.get("candidates") == ["P-2"] and claim_w is None
              and res.admin_snapshot()["orders"][o1]["assigned_item_id"] == "P-2",
              str(bw)[:300])
    return ch


# ---------------------------------------------------------------------------
# 第 3 章：在途收货直达待检→检修恢复→可再召回；跨周旧凭据查询/归还退款
# ---------------------------------------------------------------------------

def chapter_receipt_and_crossweek(rep: Reporter) -> None:
    rep.section("第 3 章 收货即待检、检修确认恢复、同一实物可再召回；跨周凭据仍可查询交回")
    ch = build_chapter()
    w, rc, res, A = ch["w"], ch["rc"], ch["res"], ch["A"]

    register_books(ch, [
        {"instrument_id": "R-T-1", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch3-inv")
    res.register_trip(
        {"trip_id": "T-R3", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 1, "arrive_slot": 2, "capacity": 1},
        request_id="ch3-trip")
    tu, cu = make_student(ch, "ch3-途生")
    bk = tu.reserve_instrument(p.LOCKER_B, "violin", 3, "ch3-book", cu)
    assert bk["ok"], bk
    res.advance_slots(1, "ch3-adv")
    res.depart_trip("T-R3", request_id="ch3-dep")
    rcid = rc.call({"op": "register_recall", "request_id": "ch3-rc",
                     "item_id": "R-T-1", "reason": "在途抽检发现故障"})["recall_id"]
    early = rc.call({"op": "complete_repair", "request_id": "ch3-fix-early",
                      "recall_id": rcid})
    rep.check("实物尚未接管到柜（仍在途）时不能确认检修 → RECALL_NOT_TAKEN_OVER",
              early["reason"] == p.RECALL_NOT_TAKEN_OVER, str(early)[:200])
    recv = res.receive_trip("T-R3", request_id="ch3-recv")
    rep.check("目标柜 B 实际收下已发车清单：R-T-1 直接进入 B 柜待检（不变成可领库存）",
              recv["ok"] and recv["recall_quarantined"] == ["R-T-1"]
              and res.admin_snapshot()["items"]["R-T-1"]["state"] == "RECALL_INSPECT"
              and res.admin_snapshot()["items"]["R-T-1"]["location"] == p.LOCKER_B,
              str(recv)[:300])
    fix = rc.call({"op": "complete_repair", "request_id": "ch3-fix",
                    "recall_id": rcid})
    rep.check("柜员凭该次召回编号确认检修完成 → R-T-1 在 B 柜恢复可用，案件闭环",
              fix["ok"] and fix["restored_locker"] == p.LOCKER_B
              and res.admin_snapshot()["items"]["R-T-1"]["state"] == "IN_STOCK"
              and rc.get_case(rcid)["recall"]["status"] == "CLOSED", str(fix)[:200])
    rc2 = rc.call({"op": "register_recall", "request_id": "ch3-rc2",
                    "item_id": "R-T-1", "reason": "复用后再次故障"})
    rep.check("同一实物此后可以再次召回（新召回编号，立即在 B 柜待检）",
              rc2["ok"] and rc2["recall_id"] != rcid
              and rc2["recall"]["inspect_locker"] == p.LOCKER_B, str(rc2)[:200])
    fix2 = rc.call({"op": "complete_repair", "request_id": "ch3-fix2",
                     "recall_id": rc2["recall_id"]})
    rep.check("第二次召回同样凭编号闭环恢复", fix2["ok"], str(fix2)[:200])

    # 跨周：第 1 周借出并召回，时钟进入第 2 周后旧凭据仍可查询与交回、退款。
    register_books(ch, [
        {"instrument_id": "O-WEEK", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch3-ow")
    zhou, c1 = make_student(ch, "ch3-小周")
    bz = zhou.walkin_borrow_at(A, "violin", c1)
    rep.check("小周第 1 周凭原凭据领到 O-WEEK", bz["ok"] and bz["instrument_id"] == "O-WEEK")
    rcow = rc.call({"op": "register_recall", "request_id": "ch3-rc-ow",
                     "item_id": "O-WEEK", "reason": "周末排练后发现故障"})["recall_id"]
    w.clock.advance_week()
    rep.check("模拟周推进到第 2 周（旧凭据对新领用已失效的情形）", w.clock.week == 2)
    q = zhou.recall_query(c1)
    rep.check("跨周后凭原借用凭据仍可查询到手上召回件与原因（不校验当前周/吊销）",
              q["ok"] and q["credential_week"] == 1 and not q["week_still_current"]
              and q["has_recalled_item_in_hand"]
              and q["recalls"][0]["reason"] == "周末排练后发现故障", str(q)[:300])
    ret = A.return_item(c1, w.issuer, presented_item_id="O-WEEK",
                         request_id="ch3-old-return")
    rep.check("旧凭据在任一试点柜仍可交回原来欠交的实物（原归还流程，不查周/吊销）",
              ret["ok"] and ret["instrument_id"] == "O-WEEK"
              and ret.get("reservation_return", {}).get("recall_quarantined"), str(ret)[:300])
    refund = zhou.refund_with_receipt(ret["receipt"])
    rep.check("付款端仍只接收本人提交的原流程归还回执：原押金一次退款成功",
              refund["ok"] and w.payment.deposit_status("ch3-小周")["status"] == "NONE",
              str(refund)[:200])
    q2 = zhou.recall_query(c1)
    act = [r for r in q2["recalls"] if r["recall_id"] == rcow][0]
    rep.check("学生随后看到处置结果：已交回 A 柜待检、原借用结清",
              act["my_action"] == "RETURNED_TO_INSPECTION", str(act)[:200])
    fixow = rc.call({"op": "complete_repair", "request_id": "ch3-fix-ow",
                      "recall_id": rcow})
    rep.check("O-WEEK 在 A 柜接管后检修闭环", fixow["ok"] and fixow["restored_locker"] == p.LOCKER_A)
    audit = cross_audit(w)
    rep.check("三方核账一致（claim==WAL==发放处台账）",
              audit["ok"], json_dumps_bad(audit))
    return ch


def json_dumps_bad(audit: dict) -> str:
    import json
    return json.dumps([c for c in audit["checks"] if not c["ok"]],
                      ensure_ascii=False)[:300]


# ---------------------------------------------------------------------------
# 第 4 章：凭原凭据在任一试点柜换发（字典序最小+预约保护+历史保留+一次退款）
# ---------------------------------------------------------------------------

def chapter_replacement(rep: Reporter) -> None:
    rep.section("第 4 章 柜上换发：核对当前应还召回编号 → 同品类本柜可用且保预约的字典序最小件")
    ch = build_chapter()
    w, rc, res, B = ch["w"], ch["rc"], ch["res"], ch["B"]

    register_books(ch, [
        {"instrument_id": "F-R", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "F-N1", "category": "violin", "locker_id": p.LOCKER_B},
        {"instrument_id": "F-N2", "category": "violin", "locker_id": p.LOCKER_B},
        {"instrument_id": "F-N3", "category": "violin", "locker_id": p.LOCKER_B},
        {"instrument_id": "F-FL", "category": "flute", "locker_id": p.LOCKER_B},
    ], "ch4-inv")
    # 一条 B 柜长笛有效预约：换小提琴不得影响它（不同品类，且整体可行性校验）。
    yue, cy = make_student(ch, "ch4-小约")
    bkf = yue.reserve_instrument(p.LOCKER_B, "flute", 6, "ch4-book-flute", cy)
    rep.check("小约持有 B 柜长笛 F-FL 的有效预约（换发后必须仍可兑现）",
              bkf["ok"] and bkf["order"]["status"] == "ACTIVE", str(bkf)[:200])
    flute_order = bkf["order"]["order_id"]

    huan, ch_cred = make_student(ch, "ch4-小换")
    bh = huan.walkin_borrow_at(ch["A"], "violin", ch_cred)
    rep.check("小换在 A 柜原领到故障小提琴 F-R（原领取历史留痕）",
              bh["ok"] and bh["instrument_id"] == "F-R", str(bh)[:200])
    rcid = rc.call({"op": "register_recall", "request_id": "ch4-rc-fr",
                     "item_id": "F-R", "reason": "排练中琴身开裂"})["recall_id"]
    q0 = huan.recall_query(ch_cred)
    rep.check("换发前学生查询确认手上召回件与原因",
              q0["has_recalled_item_in_hand"] and q0["recalls"][0]["recall_id"] == rcid)

    # 核对失败：交回的不是当前应还编号。
    wrong = huan.recall_replace_at(B, "F-N2", "ch4-rep-wrong", ch_cred)
    rep.check("柜员核对：交回 F-N2 非本借用当前应还的 F-R → RECALL_ITEM_NOT_CURRENT_DUE",
              wrong["reason"] == p.RECALL_ITEM_NOT_CURRENT_DUE
              and wrong["expected_item_id"] == "F-R", str(wrong)[:200])

    rep1 = huan.recall_replace_at(B, "F-R", "ch4-rep-1", ch_cred)
    rep.check("在 B 柜（非原领用 A 柜）凭原凭据换发成功：交回 F-R，取走字典序最小合格件 F-N1",
              rep1["ok"] and rep1["returned_item_id"] == "F-R"
              and rep1["replacement_item_id"] == "F-N1"
              and rep1["candidates"] == ["F-N1", "F-N2", "F-N3"]
              and flute_order in rep1["preserved_orders"], str(rep1)[:300])
    rep.check("换发规则：不出退款回执、不结清押金、不新增借用资格",
              rep1["receipt"] is None and rep1["deposit_settled"] is False
              and rep1["no_new_qualification"] is True
              and w.payment.deposit_status("ch4-小换")["status"] == "HELD")
    rep.check("故障件 F-R 在办理柜 B 待检；新件 F-N1 记到该借用当前欠还名下",
              res.admin_snapshot()["items"]["F-R"]["state"] == "RECALL_INSPECT"
              and res.admin_snapshot()["items"]["F-R"]["location"] == p.LOCKER_B
              and res.admin_snapshot()["items"]["F-N1"]["state"] == "OUT"
              and ex_current_due(ch, tag_of(w, ch_cred)) == "F-N1")
    wal = [b for b in B.wal_bodies() if b.get("type") == "RECALL_REPLACE"]
    rep.check("柜端写入签名 RECALL_REPLACE WAL 并送达发放处（含召回号/旧件/新件/请求号）",
              len(wal) == 1 and wal[0]["request_id"] == "ch4-rep-1"
              and wal[0]["recall_id"] == rcid and wal[0]["recalled_item_id"] == "F-R"
              and wal[0]["instrument_id"] == "F-N1"
              and w.issuer.event_delivered(wal[0]["event_id"]), str(wal)[:300])
    q1 = huan.recall_query(ch_cred)
    rep.check("学生视图：当前欠还改为 F-N1，召回案处置=已换发，历史含原领取与换发、无归还",
              q1["borrowing"]["current_due_item_id"] == "F-N1"
              and [r for r in q1["recalls"] if r["recall_id"] == rcid][0]["my_action"] == "REPLACED"
              and [h["action"] for h in q1["borrowing"]["history"]].count("BORROW") == 1
              and any(h["action"] == "RECALL_REPLACEMENT" for h in q1["borrowing"]["history"]),
              str(q1["borrowing"])[:400])

    replay = huan.recall_replace_at(B, "F-R", "ch4-rep-1", ch_cred)
    rep.check("响应丢失后同请求号重送换发 → 原结果（同一 WAL event_id），不二次交割",
              replay.get("replayed") is True and replay["event_id"] == rep1["event_id"]
              and len([b for b in B.wal_bodies() if b.get("type") == "RECALL_REPLACE"]) == 1)
    conflict = huan.recall_replace_at(B, "F-N1", "ch4-rep-1", ch_cred)
    rep.check("同请求号变更内容（改交 F-N1）→ REQUEST_ID_CONFLICT",
              conflict["reason"] == p.REQUEST_ID_CONFLICT)

    # 随后持原凭据按当前欠还编号 F-N1 归还：仍只结算原借用一次退款。
    ret = B.return_item(ch_cred, w.issuer, presented_item_id="F-N1",
                         request_id="ch4-return-n1")
    rep.check("按当前欠还编号 F-N1 走原归还流程成功，回执保留原始领取 F-R",
              ret["ok"] and ret["instrument_id"] == "F-N1"
              and ret["original_instrument_id"] == "F-R", str(ret)[:200])
    refund = huan.refund_with_receipt(ret["receipt"])
    rep.check("付款端凭本人原流程回执退还原押金（一次）",
              refund["ok"] and w.payment.deposit_status("ch4-小换")["status"] == "NONE",
              str(refund)[:200])
    rep.check("回执重放被拒 RECEIPT_REPLAY，付款台账仅 1 张已用回执",
              huan.refund_with_receipt(ret["receipt"])["reason"] == p.RECEIPT_REPLAY
              and w.payment.used_receipt_count() == 1)
    fix = rc.call({"op": "complete_repair", "request_id": "ch4-fix", "recall_id": rcid})
    rep.check("F-R 在 B 柜接管后凭召回号检修闭环、恢复可用",
              fix["ok"] and fix["restored_locker"] == p.LOCKER_B, str(fix)[:200])
    audit = cross_audit(w)
    rep.check("换发+归还+退款全程三方核账一致", audit["ok"], json_dumps_bad(audit))

    # 无合格件：唯一同品类件是某有效预约的唯一资源 → 换发被拒且状态原样，
    # 学生可另行普通归还。
    ch2 = build_chapter()
    w2, rc2, res2, A2, B2 = ch2["w"], ch2["rc"], ch2["res"], ch2["A"], ch2["B"]
    register_books(ch2, [
        {"instrument_id": "Z-R", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "Z-N", "category": "violin", "locker_id": p.LOCKER_B},
    ], "ch4b-inv")
    yu, cy2 = make_student(ch2, "ch4b-预约人")
    bk = yu.reserve_instrument(p.LOCKER_B, "violin", 5, "ch4b-book", cy2)
    rep.check("无合格件场景前置：Z-N 是 B 柜小提琴有效预约的唯一资源", bk["ok"], str(bk)[:200])
    wu, cw2 = make_student(ch2, "ch4b-小无")
    bw = wu.walkin_borrow_at(A2, "violin", cw2)
    rep.check("小无领到故障件 Z-R", bw["ok"] and bw["instrument_id"] == "Z-R")
    rcz = rc2.call({"op": "register_recall", "request_id": "ch4b-rc",
                     "item_id": "Z-R", "reason": "无替换件"})["recall_id"]
    fail = wu.recall_replace_at(B2, "Z-R", "ch4b-rep-fail", cw2)
    rep.check("取 Z-N 会破坏有效预约 → RECALL_REPLACEMENT_CONFLICT；借用与实物状态维持原样",
              fail["reason"] == p.RECALL_REPLACEMENT_CONFLICT
              and res2.admin_snapshot()["items"]["Z-R"]["state"] == "OUT"
              and res2.admin_snapshot()["items"]["Z-N"]["state"] == "IN_STOCK"
              and rc2.get_case(rcz)["recall"]["status"] == "OPEN"
              and len([b for b in B2.wal_bodies() if b.get("type") == "RECALL_REPLACE"]) == 0,
              str(fail)[:300])
    ret2 = A2.return_item(cw2, w2.issuer, presented_item_id="Z-R",
                            request_id="ch4b-normal-return")
    rep.check("学生选择另行办理普通归还：Z-R 结清原借用并在 A 柜待检",
              ret2["ok"] and ret2["instrument_id"] == "Z-R"
              and res2.admin_snapshot()["items"]["Z-R"]["state"] == "RECALL_INSPECT",
              str(ret2)[:200])
    rf2 = wu.refund_with_receipt(ret2["receipt"])
    rep.check("普通归还同样只结算原借用一次退款", rf2["ok"], str(rf2)[:200])
    fixz = rc2.call({"op": "complete_repair", "request_id": "ch4b-fix", "recall_id": rcz})
    rep.check("Z-R 检修闭环", fixz["ok"], str(fixz)[:200])
    return ch


def ex_current_due(ch: dict, tag: str) -> Optional[str]:
    r = ch["ex"].current_due_item(tag)
    return r.get("item_id") if r.get("ok") else None


# ---------------------------------------------------------------------------
# 第 5 章：离线开柜核账、重启重放、补报不覆盖、并发裁决、边界巡检
# ---------------------------------------------------------------------------

def chapter_crash_ordering(rep: Reporter) -> None:
    rep.section("第 5 章 重叠顺序：离线开柜仍算已领、重启重放、旧动作补报、并发与边界")
    ch = build_chapter()
    w, rc, res, A, B = ch["w"], ch["rc"], ch["res"], ch["A"], ch["B"]

    # 5a. 柜端已完成开柜但链路断开、事件未送达发放处：召回仍按已领处理。
    register_books(ch, [
        {"instrument_id": "K-OFF", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch5-off-inv")
    duan, cd = make_student(ch, "ch5-小断")
    w.links[p.LOCKER_A].set_online(False)
    boff = duan.walkin_borrow_at(A, "violin", cd)
    rep.check("断链下开柜+WAL 仍成功（响应/投递失败不影响柜端事实）",
              boff["ok"] and bool(boff["delivery"]["errors"]), str(boff)[:200])
    rep.check("开柜事件尚未送达发放处", not w.issuer.event_delivered(boff["event_id"]))
    roff = rc.call({"op": "register_recall", "request_id": "ch5-rc-off",
                     "item_id": "K-OFF", "reason": "离线窗口故障"})
    rep.check("事后召回不能丢失该已领事实：处置仍为学生待收回，查询可见",
              roff["ok"] and roff["recall"]["disposition"]["kind"] == "STUDENT_RETURN"
              and duan.recall_query(cd)["has_recalled_item_in_hand"], str(roff)[:200])
    w.links[p.LOCKER_A].set_online(True)
    rec = A.reconcile(w.issuer, w.verifier)
    rep.check("重连核账后 outbox 补送成功，三方核账一致，K-OFF 仍是 OUT 可追还",
              rec["ok"] and w.issuer.event_delivered(boff["event_id"])
              and res.admin_snapshot()["items"]["K-OFF"]["state"] == "OUT"
              and cross_audit(w)["ok"], str(rec)[:300])

    # 5b. 重启召回/预约/互换/柜机后，同请求号重放换发取得原结果。
    register_books(ch, [
        {"instrument_id": "K-RS", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "K-NEW", "category": "violin", "locker_id": p.LOCKER_B},
    ], "ch5-rs-inv")
    qi, cq = make_student(ch, "ch5-小启")
    bq = qi.walkin_borrow_at(A, "violin", cq)
    rep.check("小启领到 K-RS", bq["ok"] and bq["instrument_id"] == "K-RS")
    rsrc = rc.call({"op": "register_recall", "request_id": "ch5-rc-rs",
                     "item_id": "K-RS", "reason": "重启演练召回"})["recall_id"]
    rep1 = qi.recall_replace_at(B, "K-RS", "ch5-rep-rs", cq)
    rep.check("重启前换发成功", rep1["ok"] and rep1["replacement_item_id"] == "K-NEW", str(rep1)[:200])
    event_id = rep1["event_id"]
    w.restart_recall()
    w.restart_reservation()
    w.restart_exchange()
    w.restart_locker(p.LOCKER_B)
    rc2 = w.recall
    B2 = w.lockers[p.LOCKER_B]
    rep.check("四类服务/柜机重启后状态从磁盘重建，柜机重新挂接召回服务",
              B2.recall is rc2 and rc2.admin_snapshot()["cases"][rsrc]["status"] == "OPEN")
    sync = rc2.reconcile_with_lockers()
    rep.check("重启核账能从柜端 WAL 找回 RECALL_REPLACE 交割事实",
              any(e["event_id"] == event_id for e in sync["recall_replace_wal_events"]))
    replay = qi.recall_replace_at(B2, "K-RS", "ch5-rep-rs", cq)
    rep.check("重启后同请求号同内容重送换发 → 原结果（replayed，同一 event_id）",
              replay.get("replayed") is True and replay["event_id"] == event_id, str(replay)[:200])
    q = qi.recall_query(cq)
    rep.check("重启后学生查询仍显示当前欠还 K-NEW",
              q["borrowing"]["current_due_item_id"] == "K-NEW")
    fix = rc2.call({"op": "complete_repair", "request_id": "ch5-fix-rs", "recall_id": rsrc})
    rep.check("重启后仍可凭召回号确认检修闭环", fix["ok"], str(fix)[:200])

    # Restart replaced the backend instances; rebind the chapter locals/helper
    # dict to the reloaded services for the late-report flow below.
    rc, res, ex, B = rc2, w.reservation, w.exchange, B2
    ch["rc"], ch["res"], ch["ex"], ch["B"] = rc, res, ex, B

    # 5c. 补报旧动作不得覆盖后续检修状态。
    register_books(ch, [
        {"instrument_id": "K-LATE", "category": "violin", "locker_id": p.LOCKER_A},
    ], "ch5-late-inv")
    late, cl = make_student(ch, "ch5-小补")
    late.walkin_borrow_at(A, "violin", cl)
    rcl = rc2.call({"op": "register_recall", "request_id": "ch5-rc-late",
                      "item_id": "K-LATE", "reason": "补报演练"})["recall_id"]
    ret = A.return_item(cl, w.issuer, presented_item_id="K-LATE",
                          request_id="ch5-late-return")
    late.refund_with_receipt(ret["receipt"])
    rc2.call({"op": "complete_repair", "request_id": "ch5-fix-late", "recall_id": rcl})
    return_env = [e for e in A.wal
                  if open_seal(e, A.public_hex).get("type") == "RETURN"][-1]
    redelivered = w.issuer.receive_event(return_env)
    dedup_hook = res.accept_returned_item(
        "K-LATE", p.LOCKER_A, tag=tag_of(w, cl),
        return_event_id=ret["return_event_id"])
    rep.check("旧归还动作补报：发放处按 event_id 去重、备货入库钩子按回执事件去重",
              redelivered.get("dedup") is True and dedup_hook.get("dedup") is True)
    rep.check("补报不得覆盖已发生的检修状态：K-LATE 仍为 IN_STOCK、案件 CLOSED",
              res.admin_snapshot()["items"]["K-LATE"]["state"] == "IN_STOCK"
              and rc2.get_case(rcl)["recall"]["status"] == "CLOSED")
    late_fix = rc2.call({"op": "complete_repair", "request_id": "ch5-fix-late-again",
                          "recall_id": rcl})
    rep.check("对已闭环案件再次确认检修 → RECALL_CASE_CLOSED（单调不回退）",
              late_fix["reason"] == p.RECALL_CASE_CLOSED)

    # 5d. 并发：同一实物 8 个并发登记只成一案；同一凭据 8 个并发换发只交割一次。
    cc = build_chapter()
    ww, rcc, rr, BB = cc["w"], cc["rc"], cc["res"], cc["B"]
    register_books(cc, [
        {"instrument_id": "RACE-RC", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "RACE-X", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "RACE-N", "category": "violin", "locker_id": p.LOCKER_B},
    ], "ch5-race-inv")
    barrier = threading.Barrier(8)
    rc_outcomes: list = []

    def race_register(i: int) -> None:
        barrier.wait()
        rc_outcomes.append(rcc.call({
            "op": "register_recall", "request_id": f"ch5-race-rc-{i}",
            "item_id": "RACE-RC", "reason": "并发登记"}))

    threads = [threading.Thread(target=race_register, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    rc_wins = [o for o in rc_outcomes if o.get("ok")]
    rep.check("8 线程并发登记同一召回编号实物：恰好 1 案成功，其余 RECALL_OPEN_EXISTS",
              len(rc_wins) == 1
              and all(o["reason"] == p.RECALL_OPEN_EXISTS
                      for o in rc_outcomes if not o.get("ok"))
              and len(rcc.admin_snapshot()["cases"]) == 1,
              str([o.get("reason") for o in rc_outcomes]))

    rs, cr = make_student(cc, "ch5-race-stu")
    br = rs.walkin_borrow_at(cc["A"], "violin", cr)
    rep.check("并发换发前置：学生领到 RACE-X", br["ok"] and br["instrument_id"] == "RACE-X")
    rcc.call({"op": "register_recall", "request_id": "ch5-rc-race-x",
               "item_id": "RACE-X", "reason": "并发换发"})
    barrier2 = threading.Barrier(8)
    rep_outcomes: list = []

    def race_replace(i: int) -> None:
        barrier2.wait()
        rep_outcomes.append(BB.recall_replace(
            cr, ww.issuer, "RACE-X", request_id=f"ch5-race-rep-{i}"))

    threads = [threading.Thread(target=race_replace, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    rep_wins = [o for o in rep_outcomes if o.get("ok")]
    rep.check("8 线程并发同一凭据换发：恰好 1 次交割，其余因当前欠还已变更被拒",
              len(rep_wins) == 1
              and all(o["reason"] == p.RECALL_ITEM_NOT_CURRENT_DUE
                      for o in rep_outcomes if not o.get("ok"))
              and len([b for b in BB.wal_bodies() if b.get("type") == "RECALL_REPLACE"]) == 1
              and rr.admin_snapshot()["items"]["RACE-N"]["state"] == "OUT",
              str([o.get("reason") for o in rep_outcomes]))

    # 5e. 可执行信任边界巡检（含召回三项新检查）。
    checks = inspect_boundary(w)
    failed = [c["name"] for c in checks if not c["ok"]]
    rep.check("完整世界通过 trust-boundary 可执行巡检（含召回存储无身份/源码隔离/签名事件）",
              not failed, f"failures={failed}")
    ok_src, detail = recall_source_isolated()
    rep.check("召回模块源码隔离：仅依赖 protocol/codec/ed25519/idempotency/storage",
              ok_src, detail)
    blob = b"".join(f.read_bytes() for f in rc2.dir.rglob("*") if f.is_file())
    leak = [n for n in (b"stu-", b"student_id", b"payment_token", b"deposit") if n in blob]
    rep.check("召回服务磁盘存储无 student_id/押金/支付令牌字段", not leak, str(leak))
    return ch


# ---------------------------------------------------------------------------

def run() -> int:
    rep = Reporter()
    rep.say("社区学校匿名借用小乐器 —— 按实物编号召回（Recall）端到端演示")
    rep.say("范围：同时启用互换与预约的 A/B 两柜；只处理已登记实物；全程仅 Python 标准库。")
    chapter_dispositions(rep)
    chapter_cascade(rep)
    chapter_receipt_and_crossweek(rep)
    chapter_replacement(rep)
    chapter_crash_ordering(rep)

    rep.section("演示汇总")
    rep.say(f"  共执行检查项 {rep.checks} 个，失败 {len(rep.failures)} 个。")
    if rep.failures:
        for name, detail in rep.failures:
            rep.say(f"  ❌ {name} -> {detail}")
        rep.say("召回演示存在失败检查。")
        return 1
    rep.say(f"  {SUCCESS_MARK}（{rep.checks} 项不变量全部成立）")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
