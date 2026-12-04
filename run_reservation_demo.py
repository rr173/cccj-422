#!/usr/bin/env python3
"""社区学校匿名借用小乐器 —— 预约备货端到端演示（分章独立世界，可复跑）。

运行：  python3 run_reservation_demo.py
仅使用 Python 标准库。每一章在临时目录构建一个完整世界（独立密钥与状态目录），
按时间顺序演示题目全部要点；全部检查通过时退出码 0 并打印成功标记。

后端调用入口
------------
* 预约/备货/车次的统一后端入口是 ``ReservationService.call({"op": ..., ...})``
  （与 HTTP+JSON 同构；写操作带客户端 ``request_id``，同号同内容重放返回原结果）。
  op 目录：register_inventory / register_trip(s) / advance_slots /
  set_current_slot / create_reservation / cancel_reservation / my_view /
  get_order / board / admin_snapshot / depart_trip / receive_trip /
  update_trip_eta / cancel_trip / set_library_enabled / rollover_week。
* 实物领取走柜机入口 ``Locker.reserved_pickup(credential, order_id, verifier,
  issuer, request_id=...)``：预约服务先做“货已到柜”的申领前校验，随后沿用
  Verifier 周凭据 tag 原子 CAS（防双领）、模拟开柜与签名 BORROW WAL/核账。
* 学生钱包 ``Student.reserve_instrument / cancel_reservation / my_reservations /
  pickup_reserved_at / walkin_borrow_at`` 自动带上本人最新周凭据。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import inspect_boundary, payment_has_no_enumeration_api  # noqa: E402
from anonlocker.codec import open_seal  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402

SUCCESS_MARK = "预约备货演示全部检查通过"


class Reporter:
    def __init__(self) -> None:
        self.failures = []
        self.checks = 0
        self._n = 0

    def rid(self, prefix: str = "req") -> str:
        self._n += 1
        return f"{prefix}-{self._n:04d}"

    def section(self, title: str) -> None:
        print("\n" + "=" * 84)
        print(f"  {title}")
        print("=" * 84)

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
    root = Path(tempfile.mkdtemp(prefix="anonlocker_res_demo_"))
    w = build_world(root)
    res = w.enable_reservation([p.LOCKER_A, p.LOCKER_B])
    w.enable_exchange([p.LOCKER_A, p.LOCKER_B])
    return {
        "root": root, "w": w, "res": res, "ex": w.exchange,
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


# ---------------------------------------------------------------------------
# Chapter 1: 主链路 —— 录入、全局可行接单、运输、按约领取、核账
# ---------------------------------------------------------------------------

def chapter_core(rep: Reporter) -> None:
    rep.section("第 1 章 主链路：录入库存/车次 → 全局可行才接单 → 运输备货 → 按约领取")
    ch = build_chapter()
    w, res, A, B = ch["w"], ch["res"], ch["A"], ch["B"]
    rep.say(f"  世界目录：{ch['root']}（独立密钥与状态目录）")

    inv = res.register_inventory([
        {"instrument_id": "V-A-01", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "V-A-02", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "F-B-01", "category": "flute", "locker_id": p.LOCKER_B},
    ], request_id=rep.rid("inv"))
    rep.check("校方录入两柜在库实物编号/品类/柜位（3 件）",
              inv["ok"] and inv["added"] == ["V-A-01", "V-A-02", "F-B-01"], str(inv)[:200])

    tr = res.register_trips([
        {"trip_id": "T1", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 1, "arrive_slot": 2, "capacity": 2},
        {"trip_id": "T2", "origin": p.LOCKER_B, "destination": p.LOCKER_A,
         "depart_slot": 3, "arrive_slot": 4, "capacity": 1},
    ], request_id=rep.rid("trips"))
    rep.check("录入本周车次 T1(A→B 时隙1→2,车位2)、T2(B→A 时隙3→4,车位1)，品类共用车位",
              tr["ok"] and len(tr["trips"]) == 2, str(tr)[:200])

    alice, ca = make_student(ch, "demo-alice")
    bob, cb = make_student(ch, "demo-bob")
    chen, cc = make_student(ch, "demo-chen")
    dave, cd = make_student(ch, "demo-dave")

    ra = alice.reserve_instrument(p.LOCKER_B, "violin", 3, rep.rid("book-a"), ca)
    oa = ra["order"]["order_id"]
    rep.check("小安预约 B 柜小提琴·时隙3：规划 V-A-01 经 T1 备货",
              ra["ok"] and ra["preparation"]["assigned_item_id"] == "V-A-01"
              and ra["preparation"]["trip_loads"].get("T1") == ["V-A-01"], str(ra)[:300])

    rb = bob.reserve_instrument(p.LOCKER_B, "violin", 3, rep.rid("book-b"), cb)
    ob = rb["order"]["order_id"]
    rep.check("小博同柜同时隙第二单：V-A-02 与 V-A-01 共占 T1 两个车位",
              rb["ok"] and rb["preparation"]["assigned_item_id"] == "V-A-02"
              and rb["preparation"]["trip_loads"]["T1"] == ["V-A-01", "V-A-02"], str(rb)[:300])

    rc = chen.reserve_instrument(p.LOCKER_A, "flute", 6, rep.rid("book-c"), cc)
    oc = rc["order"]["order_id"]
    rep.check("小晨预约 A 柜长笛·时隙6：F-B-01 经 T2（3→4）在时隙6 前到达",
              rc["ok"] and rc["preparation"]["assigned_item_id"] == "F-B-01"
              and [l["trip_id"] for l in rc["preparation"]["route"]] == ["T2"], str(rc)[:300])

    # 第三把小提琴不存在 / T1 车位已满：新单无全局备货安排 → 拒绝且不扰动旧单。
    rd = dave.reserve_instrument(p.LOCKER_B, "violin", 3, rep.rid("book-d"), cd)
    rep.check("小戴第三单无可兑现安排 → ORDER_PLAN_INFEASIBLE，且不建单、不改旧安排",
              (not rd["ok"]) and rd["reason"] == p.ORDER_PLAN_INFEASIBLE
              and len(res.admin_snapshot()["orders"]) == 3, str(rd)[:200])
    rep.check("每张凭据同时只能有一单：小安重复下单 → ORDER_EXISTS",
              alice.reserve_instrument(p.LOCKER_B, "violin", 4, rep.rid("book-a2"), ca)
              ["reason"] == p.ORDER_EXISTS)

    t1_board = next(t for t in res.board()["trips"] if t["trip_id"] == "T1")
    rep.check("柜员看板可见待发车次 T1 的当前整份装载清单（发车前可调）",
              t1_board["status"] == "SCHEDULED" and t1_board["current_load"] == ["V-A-01", "V-A-02"])

    # 时隙 1：发车 T1
    res.advance_slots(1, rep.rid("adv1"))
    dep_rid = rep.rid("dep-t1")
    dep1 = res.depart_trip("T1", dep_rid)
    rep.check("发车确认整份清单：V-A-01/V-A-02 自此离开 A 柜（IN_TRANSIT）",
              dep1["ok"] and dep1["manifest"] == ["V-A-01", "V-A-02"]
              and res.admin_snapshot()["items"]["V-A-01"]["state"] == "IN_TRANSIT", str(dep1)[:200])
    rep.check("同一班只能发出一次（新请求号 → TRIP_ALREADY_DEPARTED）",
              res.depart_trip("T1", rep.rid("dep-t1-2"))["reason"] == p.TRIP_ALREADY_DEPARTED)
    dep_rep = res.depart_trip("T1", dep_rid)
    rep.check("响应丢失后同请求号重放发车 → 原结果 replayed，不二次搬运",
              dep_rep.get("replayed") is True and dep_rep["manifest"] == ["V-A-01", "V-A-02"])

    # 时隙 2：B 柜收货 T1
    res.advance_slots(1, rep.rid("adv2"))
    rec1 = res.receive_trip("T1", request_id=rep.rid("rec-t1"))
    rep.check("B 柜确认收下 T1 整班来件，两件入 B 柜在库（此后才能交学生/转下一班）",
              rec1["ok"] and rec1["actual_received"] == ["V-A-01", "V-A-02"]
              and res.admin_snapshot()["items"]["V-A-02"]["location"] == p.LOCKER_B, str(rec1)[:200])
    rep.check("同一班只能收下一次（→ TRIP_ALREADY_RECEIVED）",
              res.receive_trip("T1", request_id=rep.rid("rec-t1-2"))["reason"]
              == p.TRIP_ALREADY_RECEIVED)

    # 时隙 3：小安/小博领用；同时 T2 在同一时隙出发（同槽可排程，操作各自有序）
    res.advance_slots(1, rep.rid("adv3"))
    dep2 = res.depart_trip("T2", request_id=rep.rid("dep-t2"))
    rep.check("时隙3 T2 发车运 F-B-01（看板装载清单正确）",
              dep2["ok"] and dep2["manifest"] == ["F-B-01"], str(dep2)[:200])

    pa = alice.pickup_reserved_at(B, oa, "demo-pick-alice", ca)
    rep.check("小安在约定时隙3、约定柜 B 领到所约实物 V-A-01",
              pa["ok"] and pa["instrument_id"] == "V-A-01" and pa["reservation_id"] == oa, str(pa)[:300])
    pb = bob.pickup_reserved_at(B, ob, "demo-pick-bob", cb)
    rep.check("小博在 B 柜领到 V-A-02", pb["ok"] and pb["instrument_id"] == "V-A-02", str(pb)[:200])

    claim_a = w.verifier.get_claim(tag_of(w, ca))
    borrow_a = [b for lk in w.all_lockers() for b in lk.wal_bodies()
                if b.get("type") == "BORROW" and b.get("reservation_id") == oa]
    rep.check("成功领用沿用防双领：周凭据 tag 经 Verifier 唯一 CAS（落 B 柜），"
              "签名 BORROW WAL 含预约号+实物编号",
              claim_a is not None and claim_a["locker_id"] == p.LOCKER_B
              and len(borrow_a) == 1 and borrow_a[0]["instrument_id"] == "V-A-01")
    pa_rep = alice.pickup_reserved_at(B, oa, "demo-pick-alice", ca)
    rep.check("领用响应丢失后同请求号重放 → 同一 event_id，该预约恰好一条 BORROW",
              pa_rep.get("replayed") is True and pa_rep["event_id"] == pa["event_id"]
              and len([b for b in B.wal_bodies() if b.get("reservation_id") == oa]) == 1)

    # 时隙 4 收 T2；时隙 6 小晨领用
    res.advance_slots(1, rep.rid("adv4"))
    rec2 = res.receive_trip("T2", request_id=rep.rid("rec-t2"))
    rep.check("A 柜收下 T2 来件 F-B-01", rec2["ok"] and rec2["actual_received"] == ["F-B-01"])
    res.advance_slots(2, rep.rid("adv6"))
    pc = chen.pickup_reserved_at(A, oc, "demo-pick-chen", cc)
    rep.check("小晨在 A 柜时隙6 领到经 T2 备货的 F-B-01",
              pc["ok"] and pc["instrument_id"] == "F-B-01", str(pc)[:200])

    audit = cross_audit(w)
    rep.check("三方核账一致（Verifier claim == 柜端 WAL == 发放处匿名台账）",
              audit["ok"], json.dumps([c for c in audit["checks"] if not c["ok"]], ensure_ascii=False)[:400])
    return ch, {"alice": (alice, ca, oa, pa["event_id"]), "bob": (bob, cb, ob, pb["event_id"])}


# ---------------------------------------------------------------------------
# Chapter 2: 取消 / 过期 / 凭据取消释放预约
# ---------------------------------------------------------------------------

def chapter_release(rep: Reporter) -> None:
    rep.section("第 2 章 释放预约：主动取消、超过预约时隙、周凭据被取消")
    ch = build_chapter()
    res, A = ch["res"], ch["A"]
    res.register_inventory([
        {"instrument_id": "V-C-01", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "F-D-01", "category": "flute", "locker_id": p.LOCKER_B},
    ], request_id=rep.rid("inv"))
    res.register_trips([
        {"trip_id": "T4", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 7, "arrive_slot": 8, "capacity": 1},
    ], request_id=rep.rid("trips"))

    di, ci = make_student(ch, "demo-di")
    rd = di.reserve_instrument(p.LOCKER_B, "violin", 9, rep.rid("book-di"), ci)
    oi = rd["order"]["order_id"]
    rep.check("小迪预约 B 柜小提琴时隙9，规划 V-C-01 经 T4",
              rd["ok"] and rd["preparation"]["trip_loads"].get("T4") == ["V-C-01"], str(rd)[:200])
    cd = di.cancel_reservation(rep.rid("cancel-di"), oi, ci)
    rep.check("主动取消：订单 CANCELLED；重新备货后 T4 可调清单清空，实物仍在 A 柜",
              cd["ok"] and cd["status"] == "CANCELLED"
              and res.admin_snapshot()["trips"]["T4"]["planned_load"] == []
              and res.admin_snapshot()["items"]["V-C-01"]["location"] == p.LOCKER_A, str(cd)[:200])

    en, ce = make_student(ch, "demo-en")
    re_ = en.reserve_instrument(p.LOCKER_A, "violin", 10, rep.rid("book-en"), ce)
    oe = re_["order"]["order_id"]
    rep.check("小恩改约 A 柜本地小提琴时隙10（V-C-01 空路径，无需运输）",
              re_["ok"] and re_["preparation"]["assigned_item_id"] == "V-C-01"
              and re_["preparation"]["route"] == [])
    res.set_current_slot(11, request_id=rep.rid("slot11"))
    rep.check("时隙越过预约时隙10：预约自动 EXPIRED",
              en.get_reservation(oe, ce)["order"]["status"] == "EXPIRED")
    pk = en.pickup_reserved_at(A, oe, "demo-pick-en", ce)
    rep.check("过期领用被拒 ORDER_EXPIRED，且周凭据未被 claim",
              pk.get("reason") == p.ORDER_EXPIRED
              and ch["w"].verifier.get_claim(tag_of(ch["w"], ce)) is None, str(pk)[:200])

    fen, cf = make_student(ch, "demo-fen")
    rf = fen.reserve_instrument(p.LOCKER_B, "flute", 12, rep.rid("book-fen"), cf)
    of = rf["order"]["order_id"]
    rep.check("小芬预约 B 柜本地长笛 F-D-01 时隙12", rf["ok"])
    canceled = fen.cancel_deposit()
    rep.check("取消周凭据（发放处同步发布吊销纪元）→ 预约经钩子同步释放为 CANCELLED，"
              "Verifier 中该 tag 已吊销",
              canceled["ok"] and of in canceled.get("reservation", {}).get("released_order_ids", [])
              and res.my_view(cf)["orders"][0]["status"] == "CANCELLED"
              and ch["w"].verifier.is_revoked(tag_of(ch["w"], cf)), str(canceled)[:200])


# ---------------------------------------------------------------------------
# Chapter 3: 扰动后重新备货 + 接单顺序贪心保护 + ETA
# ---------------------------------------------------------------------------

def chapter_protection_missed(rep: Reporter) -> None:
    rep.section("第 3 章（a） 车次到点未发：按接单先后贪心保住，其余标记无法兑现并告知")
    ch = build_chapter()
    res = ch["res"]
    res.register_inventory([
        {"instrument_id": "L-B-01", "category": "violin", "locker_id": p.LOCKER_B},
        {"instrument_id": "L-A-01", "category": "violin", "locker_id": p.LOCKER_A},
    ], request_id=rep.rid("inv"))
    res.register_trips([
        {"trip_id": "T5", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 12, "arrive_slot": 13, "capacity": 1},
    ], request_id=rep.rid("tr"))
    geng, cg = make_student(ch, "demo-geng")
    xin, cx = make_student(ch, "demo-xin")
    rg = geng.reserve_instrument(p.LOCKER_B, "violin", 16, rep.rid("book-geng"), cg)
    og = rg["order"]["order_id"]
    rx = xin.reserve_instrument(p.LOCKER_B, "violin", 16, rep.rid("book-xin"), cx)
    ox = rx["order"]["order_id"]
    rep.check("小庚（更早接单）用 B 柜本地 L-B-01；小辛靠 T5 运 L-A-01",
              rg["preparation"]["assigned_item_id"] == "L-B-01"
              and rx["preparation"]["assigned_item_id"] == "L-A-01"
              and rx["preparation"]["trip_loads"]["T5"] == ["L-A-01"])
    res.set_current_slot(13, request_id=rep.rid("slot13"))
    t5 = next(t for t in res.board()["trips"] if t["trip_id"] == "T5")
    rep.check("T5 到点未发、时隙过去后 → MISSED 不可再用", t5["status"] == "MISSED")
    gv = geng.get_reservation(og, cg)["order"]
    xv = xin.get_reservation(ox, cx)["order"]
    rep.check("贪心保护：小庚仍 ACTIVE；小辛 UNFULFILLABLE 且本人视图有告知通知",
              gv["status"] == "ACTIVE" and xv["status"] == "UNFULFILLABLE"
              and (xv["notice"] or {}).get("kind") == "UNFULFILLABLE",
              f"geng={gv['status']} xin={xv['status']}")


def chapter_trip_cancel(rep: Reporter) -> None:
    rep.section("第 3 章（b） 校方出发前取消车次：按新条件重新备货")
    ch = build_chapter()
    res = ch["res"]
    res.register_inventory([
        {"instrument_id": "M-A-01", "category": "violin", "locker_id": p.LOCKER_A},
    ], request_id=rep.rid("inv"))
    res.register_trips([
        {"trip_id": "T6", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 18, "arrive_slot": 19, "capacity": 1},
    ], request_id=rep.rid("tr"))
    ren, cr = make_student(ch, "demo-ren")
    rr = ren.reserve_instrument(p.LOCKER_B, "violin", 21, rep.rid("book-ren"), cr)
    orn = rr["order"]["order_id"]
    rep.check("小壬规划 M-A-01 经 T6",
              rr["ok"] and rr["preparation"]["assigned_item_id"] == "M-A-01"
              and rr["preparation"]["trip_loads"].get("T6") == ["M-A-01"], str(rr)[:200])
    ct = res.cancel_trip("T6", request_id=rep.rid("cancel-t6"))
    rep.check("校方在出发前取消 T6 → 重备货后小壬无替代安排，"
              "标记 UNFULFILLABLE 并在本人视图告知",
              ct["ok"] and ct["board"]["status"] == "CANCELLED"
              and ren.get_reservation(orn, cr)["order"]["status"] == "UNFULFILLABLE", str(ct)[:200])


def chapter_eta_delay(rep: Reporter) -> None:
    rep.section("第 3 章（c） 已发车晚点：逾期不计备货，补登更晚到达后保住预约并领取")
    ch = build_chapter()
    w, res, B = ch["w"], ch["res"], ch["B"]
    res.register_inventory([
        {"instrument_id": "E-A-01", "category": "cello", "locker_id": p.LOCKER_A},
    ], request_id=rep.rid("inv"))
    res.register_trips([
        {"trip_id": "T7", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 18, "arrive_slot": 19, "capacity": 1},
    ], request_id=rep.rid("tr"))
    gui, cgu = make_student(ch, "demo-gui")
    rgui = gui.reserve_instrument(p.LOCKER_B, "cello", 23, rep.rid("book-gui"), cgu)
    ogui = rgui["order"]["order_id"]
    dep7 = res.depart_trip("T7", request_id=rep.rid("dep-t7"))
    rep.check("T7 发车运 E-A-01", dep7["ok"] and dep7["manifest"] == ["E-A-01"])
    res.set_current_slot(20, request_id=rep.rid("slot20"))  # 越过计划到达 19
    t7o = next(t for t in res.board()["trips"] if t["trip_id"] == "T7")
    rep.check("超过计划到达仍未收 → T7 overdue，在途件暂不计入备货（订单仍 ACTIVE）",
              t7o["overdue"] is True and t7o["status"] == "DEPARTED"
              and gui.get_reservation(ogui, cgu)["order"]["status"] == "ACTIVE")
    eta = res.update_trip_eta("T7", 22, request_id=rep.rid("eta7"))
    rep.check("补登更晚到达22 → 重备货保住小癸（预约时隙23）",
              eta["ok"] and eta["board"]["arrive_slot"] == 22
              and eta["replan"]["kept_order_ids"] == [ogui], str(eta)[:200])
    rep.check("ETA 不得早于/等于原计划 → ETA_NOT_LATER",
              res.update_trip_eta("T7", 19, request_id=rep.rid("eta-bad"))["reason"]
              == p.ETA_NOT_LATER)
    res.set_current_slot(22, request_id=rep.rid("slot22"))
    rep.check("B 柜在新到达时隙收下 T7",
              res.receive_trip("T7", request_id=rep.rid("rec-t7"))["ok"])
    res.set_current_slot(23, request_id=rep.rid("slot23"))
    pg = gui.pickup_reserved_at(B, ogui, "demo-pick-gui", cgu)
    rep.check("小癸按时隙23 领到延期到货的 E-A-01",
              pg["ok"] and pg["instrument_id"] == "E-A-01", str(pg)[:200])


# ---------------------------------------------------------------------------
# Chapter 4: 在途失败不耗票 + 幂等重试
# ---------------------------------------------------------------------------

def chapter_intransit(rep: Reporter) -> None:
    rep.section("第 4 章 到件在路上：领用失败不消耗周凭据；收货后重试成功且幂等")
    ch = build_chapter()
    w, res, B = ch["w"], ch["res"], ch["B"]
    res.register_inventory([
        {"instrument_id": "Z-A-01", "category": "viola", "locker_id": p.LOCKER_A},
    ], request_id=rep.rid("inv"))
    res.register_trips([
        {"trip_id": "T8", "origin": p.LOCKER_A, "destination": p.LOCKER_B,
         "depart_slot": 24, "arrive_slot": 25, "capacity": 1},
    ], request_id=rep.rid("tr"))
    jia, cj = make_student(ch, "demo-jia")
    rj = jia.reserve_instrument(p.LOCKER_B, "viola", 25, rep.rid("book-jia"), cj)
    oj = rj["order"]["order_id"]
    res.set_current_slot(24, request_id=rep.rid("slot24"))
    rep.check("T8 发车", res.depart_trip("T8", request_id=rep.rid("dep"))["ok"])
    res.set_current_slot(25, request_id=rep.rid("slot25"))  # 领用=到达同槽，先未收货
    pf = jia.pickup_reserved_at(B, oj, "demo-pick-jia-fail", cj)
    rep.check("未收货时领用 → GOODS_NOT_ARRIVED，且 Verifier 无该 tag claim（周凭据未消耗）",
              pf.get("reason") == p.GOODS_NOT_ARRIVED
              and w.verifier.get_claim(tag_of(w, cj)) is None, str(pf)[:200])
    rep.check("B 柜先收下 T8（同槽排程、实际先收货）",
              res.receive_trip("T8", request_id=rep.rid("rec"))["ok"])
    pok = jia.pickup_reserved_at(B, oj, "demo-pick-jia-ok", cj)
    rep.check("收货后新请求号重试 → 成功领到 Z-A-01，周凭据完成唯一 claim（落 B 柜）",
              pok["ok"] and pok["instrument_id"] == "Z-A-01"
              and w.verifier.get_claim(tag_of(w, cj))["locker_id"] == p.LOCKER_B, str(pok)[:200])
    preplay = jia.pickup_reserved_at(B, oj, "demo-pick-jia-ok", cj)
    rep.check("成功领用请求号重放 → 同一 event_id（replayed），不二次开柜",
              preplay.get("replayed") is True and preplay["event_id"] == pok["event_id"]
              and len([b for b in B.wal_bodies() if b.get("reservation_id") == oj]) == 1)


# ---------------------------------------------------------------------------
# Chapter 5: 取消后现场领用 + 取走后其他预约仍可兑现
# ---------------------------------------------------------------------------

def chapter_walkin(rep: Reporter) -> None:
    rep.section("第 5 章 取消后走现场领用：只交在库实物，且不破坏其他有效预约")
    ch = build_chapter()
    res, B = ch["res"], ch["B"]
    res.register_inventory([
        {"instrument_id": "W-B-01", "category": "violin", "locker_id": p.LOCKER_B},
        {"instrument_id": "W-B-02", "category": "violin", "locker_id": p.LOCKER_B},
    ], request_id=rep.rid("inv"))
    yi, cy = make_student(ch, "demo-yi")
    bing, cbi = make_student(ch, "demo-bing")
    ry = yi.reserve_instrument(p.LOCKER_B, "violin", 28, rep.rid("book-yi"), cy)
    oy = ry["order"]["order_id"]
    rb = bing.reserve_instrument(p.LOCKER_B, "violin", 30, rep.rid("book-bing"), cbi)
    ob = rb["order"]["order_id"]
    rep.check("两单分别规划 W-B-01 / W-B-02（均为 B 柜本地在库）",
              ry["preparation"]["assigned_item_id"] == "W-B-01"
              and rb["preparation"]["assigned_item_id"] == "W-B-02")
    rep.check("持有有效预约的凭据直接走现场领用 → ORDER_ALREADY_ACTIVE（引导先取消），不耗票",
              bing.walkin_borrow_at(B, category="violin", credential=cbi)["reason"]
              == p.ORDER_ALREADY_ACTIVE
              and ch["w"].verifier.get_claim(tag_of(ch["w"], cbi)) is None)
    yi.cancel_reservation(rep.rid("cancel-yi"), oy, cy)
    wi = yi.walkin_borrow_at(B, category="violin", credential=cy)
    rep.check("小乙取消后现场领用成功，柜端只交付在库实物 W-B-01",
              wi["ok"] and wi["instrument_id"] == "W-B-01", str(wi)[:200])
    reassigned = res.admin_snapshot()["orders"][ob]["assigned_item_id"]
    rep.check("取走 W-B-01 后规划自动把小丙改配到仍在库的 W-B-02（其他有效预约仍可兑现）",
              reassigned == "W-B-02", f"actual={reassigned}")
    res.set_current_slot(30, request_id=rep.rid("slot30"))
    pb = bing.pickup_reserved_at(B, ob, "demo-pick-bing", cbi)
    rep.check("小丙按时隙30 领到改配后的 W-B-02",
              pb["ok"] and pb["instrument_id"] == "W-B-02", str(pb)[:200])


# ---------------------------------------------------------------------------
# Chapter 6: 归还按实际编号入库（含互换后归还）+ 退款
# ---------------------------------------------------------------------------

def chapter_returns_swap(rep: Reporter) -> None:
    rep.section("第 6 章 归还按来件实际编号入收件柜库存（含互换后归还），回执照常退款")
    ch = build_chapter()
    w, res, ex, A, B = ch["w"], ch["res"], ch["ex"], ch["A"], ch["B"]
    res.register_inventory([
        {"instrument_id": "SW-X", "category": "violin", "locker_id": p.LOCKER_A},
        {"instrument_id": "SW-Y", "category": "violin", "locker_id": p.LOCKER_B},
    ], request_id=rep.rid("inv"))
    ex.register_catalog([
        {"instrument_id": "SW-X", "category": "violin"},
        {"instrument_id": "SW-Y", "category": "violin"},
    ], request_id=rep.rid("cat"))
    sa, ca = make_student(ch, "demo-swap-a")
    sb, cb = make_student(ch, "demo-swap-b")
    oa = sa.reserve_instrument(p.LOCKER_A, "violin", 1, rep.rid("book-a"), ca)["order"]["order_id"]
    ob = sb.reserve_instrument(p.LOCKER_B, "violin", 1, rep.rid("book-b"), cb)["order"]["order_id"]
    res.set_current_slot(1, request_id=rep.rid("slot1"))
    pa = sa.pickup_reserved_at(A, oa, "demo-pick-sa", ca)
    pb = sb.pickup_reserved_at(B, ob, "demo-pick-sb", cb)
    rep.check("两位同学凭预约在各自约定柜领到 SW-X / SW-Y",
              pa["ok"] and pa["instrument_id"] == "SW-X"
              and pb["ok"] and pb["instrument_id"] == "SW-Y", f"{pa.get('reason')} {pb.get('reason')}")

    ia = sa.register_exchange_intent(["violin"], rep.rid("int-a"), ca)
    ib = sb.register_exchange_intent(["violin"], rep.rid("int-b"), cb)
    m = ex.match([ia["intent"]["intent_id"], ib["intent"]["intent_id"]], request_id=rep.rid("match"))
    rep.check("两把预约乐器进入既有互换撮合，形成 2 人环",
              ia["ok"] and ib["ok"] and len(m["rings"]) == 1,
              f"{ia.get('reason')} {ib.get('reason')} rings={len(m.get('rings', []))}")
    ring = m["rings"][0]
    conf_a = sa.confirm_exchange_plan(ring["plan_id"], rep.rid("conf-a"), ca)
    conf_b = sb.confirm_exchange_plan(ring["plan_id"], rep.rid("conf-b"), cb)
    rep.check("双方确认后末份确认同事务换手：小安持 SW-Y、小博持 SW-X",
              conf_a.get("ok") and conf_b.get("settled") is True, str(conf_b)[:200])

    ret_a = sa.return_exchanged_at(A, "SW-Y", request_id="demo-ret-sa", credential=ca)
    rep.check("小安按换到手的实际编号 SW-Y 在 A 柜归还：事件保留原取 SW-X，"
              "预约库存把实际来件 SW-Y 记入 A 柜在库",
              ret_a.get("ok") and ret_a["instrument_id"] == "SW-Y"
              and ret_a.get("original_instrument_id") == "SW-X"
              and res.admin_snapshot()["items"]["SW-Y"]["location"] == p.LOCKER_A
              and res.admin_snapshot()["items"]["SW-Y"]["state"] == "IN_STOCK", str(ret_a)[:300])
    refund = sa.refund_with_receipt(ret_a["receipt"])
    rep.check("柜端签名归还回执经付款端单次使用核验，退还小安原押金",
              refund.get("ok"), str(refund)[:200])

    ret_b = sb.return_exchanged_at(B, "SW-X", request_id="demo-ret-sb", credential=cb)
    rep.check("小博按换入的实际编号 SW-X 在 B 柜归还 → 预约库存入 B 柜",
              ret_b.get("ok") and ret_b["instrument_id"] == "SW-X"
              and res.admin_snapshot()["items"]["SW-X"]["location"] == p.LOCKER_B
              and res.admin_snapshot()["items"]["SW-X"]["state"] == "IN_STOCK", str(ret_b)[:200])
    audit = cross_audit(w)
    rep.check("含互换+预约+归还的世界三方核账仍一致", audit["ok"],
              json.dumps([c for c in audit["checks"] if not c["ok"]], ensure_ascii=False)[:300])


# ---------------------------------------------------------------------------
# Chapter 7: 重启/重放 + 边界与隐私巡检
# ---------------------------------------------------------------------------

def chapter_restart_boundary(rep: Reporter) -> None:
    rep.section("第 7 章 重启与响应丢失：事实不丢、重放不重复；信任边界巡检")
    ch = build_chapter()
    w, res, B = ch["w"], ch["res"], ch["B"]
    res.register_inventory([
        {"instrument_id": "R1", "category": "violin", "locker_id": p.LOCKER_B},
    ], request_id=rep.rid("inv"))
    s, c = make_student(ch, "demo-restart")
    oid = s.reserve_instrument(p.LOCKER_B, "violin", 2, rep.rid("book"), c)["order"]["order_id"]
    res.set_current_slot(2, request_id=rep.rid("slot2"))
    pk = s.pickup_reserved_at(B, oid, "demo-pick-restart", c)
    rep.check("重启前领用成功（R1，event 已落 B 柜 WAL）", pk["ok"], str(pk)[:200])
    ev = pk["event_id"]

    res2 = w.restart_reservation()
    rep.check("预约服务重启：订单/库存/请求号台账从 reservation/ 磁盘恢复（订单 FULFILLED）",
              res2.admin_snapshot()["orders"][oid]["status"] == "FULFILLED"
              and res2.admin_snapshot()["items"]["R1"]["state"] == "OUT")
    replay1 = s.pickup_reserved_at(B, oid, "demo-pick-restart", c)
    rep.check("预约服务重启后重放同一领用请求号 → 原 event（replayed），不二次开柜",
              replay1.get("replayed") is True and replay1["event_id"] == ev)

    B2 = w.restart_locker(p.LOCKER_B)
    replay2 = s.pickup_reserved_at(B2, oid, "demo-pick-restart", c)
    borrows = [b for b in B2.wal_bodies() if b.get("reservation_id") == oid]
    rep.check("柜机重启后再重放 → 仍为同一 event，该预约恰好一条 BORROW、Verifier 恰好一个 claim",
              replay2.get("replayed") is True and replay2["event_id"] == ev
              and len(borrows) == 1 and len(w.verifier.all_claims()) == 1)
    rep.check("重启核账后三方账一致", cross_audit(w)["ok"])

    # 边界巡检（含本世界的预约+互换装配）。
    checks = inspect_boundary(w)
    failed = [c["name"] for c in checks if not c["ok"]]
    for bc in checks:
        rep.check(bc["name"], bc["ok"],
                  json.dumps(bc["detail"], ensure_ascii=False)[:260] if not bc["ok"] else "")
    blob = b"".join(f.read_bytes() for f in res2.dir.rglob("*") if f.is_file())
    leak = [n for n in (b"stu-", b"student_id", b"payment_token", b"deposit") if n in blob]
    rep.check("预约服务磁盘存储无 student_id/押金/支付令牌（仅 tag/实物/车次/订单）",
              not leak, f"hits={leak}")
    view = s.my_reservations(c)
    rep.check("学生预约视图只含本人订单（投影无 tag 字段、无他人数据）",
              len(view["orders"]) == 1 and view["orders"][0]["order_id"] == oid
              and "tag" not in json.dumps(view["orders"][0]))
    ok_api, bad_api = payment_has_no_enumeration_api()
    rep.check("付款端仍无借用/预约名单枚举接口（源码隔离不变）", ok_api and not bad_api, str(bad_api))


def run() -> int:
    rep = Reporter()
    print("社区学校匿名借用小乐器 · 预约备货（预约 + 两柜定时运输备货）端到端演示")
    print("零第三方依赖（Python 标准库）；只模拟状态流转与签名日志，不驱动真实硬件。")
    chapter_core(rep)
    chapter_release(rep)
    chapter_protection_missed(rep)
    chapter_trip_cancel(rep)
    chapter_eta_delay(rep)
    chapter_intransit(rep)
    chapter_walkin(rep)
    chapter_returns_swap(rep)
    chapter_restart_boundary(rep)

    rep.section("演示结论")
    rep.say(f"  共执行检查项 {rep.checks} 个，失败 {len(rep.failures)} 个。")
    if rep.failures:
        for name, detail in rep.failures:
            rep.say(f"  FAILED: {name} :: {detail}")
        print("\n❌ 预约备货演示存在未通过的不变量。")
        return 1
    print(f"\n🎉 {SUCCESS_MARK}：全局可行才接单、两柜定时运输备货、整单发车/单次收货、")
    print("   约定时隙凭原周凭据防双领领取指定实物、在途失败不耗票、取消/过期/凭据取消释放、")
    print("   扰动后按接单顺序保护与无法兑现告知、取消后现场领用不破坏其他预约、")
    print("   归还按实际编号入库（含互换）、请求号幂等与重启核账、匿名边界与付款端无枚举面全部成立。")
    print(SUCCESS_MARK)
    return 0


if __name__ == "__main__":
    sys.exit(run())
