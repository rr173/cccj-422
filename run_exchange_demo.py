#!/usr/bin/env python3
"""社区学校匿名借用小乐器 —— 互换（二人对换 / 三人轮换）端到端演示。

运行：  python3 run_exchange_demo.py
仅使用 Python 标准库，与既有 run_demo.py 共用同一套模拟世界（押金、匿名周凭据、
双柜、WAL/核账、归还回执退款、信任边界），在其上新增 anonlocker.exchange
互换后端。本脚本按时间顺序演示题目全部要点：

  1. 校方登记可参与互换的实物编号与品类；学生凭本周匿名凭据报名，以手上实物出价
  2. 一次 ≤18 份意向的撮合：找出互不重叠的二人/三人闭环；
     先最大化换成人數，再按登记序列、再按换入实物编号字典序定胜负
  3. 各环分别待确认；参与人凭自己的凭据只看到自己交出/换入的编号与品类；
     最后一份确认与模拟换手在同一事务办成，此前各人仍持有原物
  4. 成交后按换到手的实物在开启互换的柜端归还：错件拒收、原始取货记录保留、
     回执仍退本人原押金；归还请求号重放取得原回执
  5. 撤回 / 重报 / 归还 / 换周使待确认方案失效；余留意向可再撮合，旧确认不带入
  6. 请求号幂等 + 服务重启后重送同一操作取得原结果；同号改内容拒绝
  7. 换周后旧意向失效，新周凭据可继续报名
  8. 信任边界巡检：互换存储无 student_id/押金/支付令牌，参与人视图无他人代号

只模拟状态流转与签名日志，不驱动真实硬件，互换全程不新开柜、不收退押金。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import inspect_boundary  # noqa: E402
from anonlocker.codec import open_seal  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402

SUCCESS_MARK = "互换演示全部检查通过"


def short(value: Any, keep: int = 20) -> str:
    if value is None:
        return "-"
    s = str(value)
    return s if len(s) <= keep else s[:keep] + "…"


class Reporter:
    def __init__(self) -> None:
        self.failures: List[tuple] = []
        self.checks = 0
        self._n = 0

    def rid(self, prefix: str = "req-demo") -> str:
        self._n += 1
        # 请求号不含任何学生身份子串（它们会成为幂等表的键）。
        return f"{prefix}-{self._n:04d}"

    def section(self, title: str) -> None:
        print("\n" + "=" * 80)
        print(f"  {title}")
        print("=" * 80)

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


class Actor:
    def __init__(self, sid: str, w: Any, locker: Any, category: str,
                 rep: Reporter):
        self.sid = sid
        self.w = w
        self.rep = rep
        self.student = Student(sid, w, name=sid)
        pay = self.student.pay_deposit(100)
        assert pay.get("ok"), pay
        issued = self.student.fetch_weekly_credential()
        assert issued.get("ok"), issued
        self.cred = issued["credential"]
        opened = self.student.borrow_at(locker, self.cred)
        assert opened.get("ok"), opened
        self.item = opened["instrument_id"]
        self.category = category
        self.tag = open_seal(self.cred, w.issuer_key.public_hex)["tag"]
        self.intent_id: str | None = None
        self.plan_id: str | None = None

    def register_catalog(self) -> Dict[str, Any]:
        return self.w.exchange.register_catalog(
            [{"instrument_id": self.item, "category": self.category}],
            request_id=self.rep.rid("cat"),
        )

    def register_intent(self, wants: List[str], rid: str | None = None) -> Dict[str, Any]:
        r = self.student.register_exchange_intent(wants, rid or self.rep.rid("reg"),
                                                  self.cred)
        if r.get("ok"):
            self.intent_id = r["intent"]["intent_id"]
        return r

    def withdraw(self, rid: str | None = None) -> Dict[str, Any]:
        return self.student.withdraw_exchange_intent(
            rid or self.rep.rid("wd"), self.cred)

    def confirm(self, plan_id: str, rid: str | None = None) -> Dict[str, Any]:
        return self.student.confirm_exchange_plan(
            plan_id, rid or self.rep.rid("cfm"), self.cred)

    def view_plan(self, plan_id: str) -> Dict[str, Any]:
        return self.student.get_exchange_plan(plan_id, self.cred)

    def return_item(self, locker: Any, item_id: str, rid: str | None = None) -> Dict[str, Any]:
        return self.student.return_exchanged_at(
            locker, item_id, request_id=rid or self.rep.rid("ret"),
            credential=self.cred)


def run() -> int:
    rep = Reporter()
    tmp_root = Path(tempfile.mkdtemp(prefix="anonlocker_exchange_demo_"))
    w = build_world(tmp_root)
    ex = w.enable_exchange([p.LOCKER_A, p.LOCKER_B])
    A, B = w.lockers[p.LOCKER_A], w.lockers[p.LOCKER_B]
    rep.say(f"模拟世界状态目录: {w.root}")
    rep.say("互换后端 anonlocker.exchange.ExchangeService 与发放处/核验/柜端/付款端")
    rep.say("同进程装配、独立状态目录 exchange/（Ed25519 签名事件日志 + 原子状态 + 请求号台账）。")

    # --------------------------------------------------------------- 1 catalog
    rep.section("1. 校方登记可参与互换的实物编号与品类；学生凭本周凭据报到")
    jia = Actor("stu-ex-jia", w, A, "violin", rep)      # 甲：小提琴
    yi = Actor("stu-ex-yi", w, B, "flute", rep)        # 乙：长笛
    bing = Actor("stu-ex-bing", w, A, "clarinet", rep)  # 丙：单簧管
    ding = Actor("stu-ex-ding", w, B, "trumpet", rep)  # 丁：小号
    wu = Actor("stu-ex-wu", w, A, "sax", rep)          # 戊：萨克斯
    for actor in (jia, yi, bing, ding, wu):
        cr = actor.register_catalog()
        rep.check(f"校方登记 {short(actor.item)} = {actor.category}", cr["ok"], str(cr))
    catalog = ex.catalog()
    rep.say("  互换实物目录（仅编号↔品类，不含学生身份）:")
    for iid, rec in sorted(catalog.items()):
        rep.say(f"    {short(iid, 26):<28} 品类={rec['category']}")
    rep.say("  柜端开柜时分配的实物编号即校方登记的实物编号；原始 BORROW 记录永久保留。")

    # 报名：每人列出愿意换入的品类；出价就是当时手上的实物。
    regs = [
        (jia, ["flute"]),
        (yi, ["violin"]),
        (bing, ["trumpet"]),
        (ding, ["sax"]),
        (wu, ["clarinet"]),
    ]
    ids: List[str] = []
    for actor, wants in regs:
        r = actor.register_intent(wants)
        rep.check(f"{actor.sid} 提交意向（出价 {short(actor.item)} / 愿换 {wants}）",
                  r["ok"], str(r))
        ids.append(actor.intent_id)  # type: ignore[arg-type]
        rep.say(f"    intent={short(actor.intent_id, 22)} 登记序号 seq={r['seq']}")

    # --------------------------------------------------------------- 2 match
    rep.section("2. 一次撮合 5 份意向（≤18）：一个二人环 + 一个三人环，确定性排序")
    match_rid = rep.rid("match")
    m = ex.match(ids, match_rid)
    rep.check("撮合成功且覆盖 5 人（2+3 互不重叠闭环）",
              m["ok"] and m["coverage"] == 5 and sorted(r["cycle_size"] for r in m["rings"]) == [2, 3],
              json.dumps(m, ensure_ascii=False)[:800])
    rep.say(f"  match_id={short(m['match_id'], 24)}  排序键 tie_key={m['tie_key']}")
    ring2 = next(r for r in m["rings"] if r["cycle_size"] == 2)
    ring3 = next(r for r in m["rings"] if r["cycle_size"] == 3)
    jia.plan_id = ring2["plan_id"]; yi.plan_id = ring2["plan_id"]
    bing.plan_id = ring3["plan_id"]; ding.plan_id = ring3["plan_id"]; wu.plan_id = ring3["plan_id"]
    rep.say("  二人环（甲↔乙）:")
    for mem in ring2["members"]:
        rep.say(f"    seq={mem['seq']} 交出 {short(mem['give_item_id'],22)}({mem['give_category']}) "
                f"-> 换入 {short(mem['receive_item_id'],22)}({mem['receive_category']})")
    rep.say("  三人环（丙→戊→丁→丙 的可行方向）:")
    for mem in ring3["members"]:
        rep.say(f"    seq={mem['seq']} 交出 {short(mem['give_item_id'],22)}({mem['give_category']}) "
                f"-> 换入 {short(mem['receive_item_id'],22)}({mem['receive_category']})")
    rep.check("二人环正是 甲的小提琴↔乙的长笛",
              ring2["members"][0]["give_item_id"] == jia.item
              and ring2["members"][0]["receive_item_id"] == yi.item
              and ring2["members"][1]["receive_item_id"] == jia.item)
    rep.check("三人环各人换入的均为自己接受的品类",
              {mem["tag"] for mem in ring3["members"]} == {bing.tag, ding.tag, wu.tag}
              and bing.view_plan(ring3["plan_id"])["plan"]["receive"]["category"] == "trumpet")

    # Tie-break demonstration with four fully-compatible actors.
    rep.section("2b. 并列时的字典序裁决：4 人全兼容，三种二人配对中取换入编号序列最小者")
    geng = Actor("stu-ex-geng", w, A, "percussion", rep)
    xin = Actor("stu-ex-xin", w, B, "percussion", rep)
    ren = Actor("stu-ex-ren", w, A, "percussion", rep)
    gui = Actor("stu-ex-gui", w, B, "percussion", rep)
    for a4 in (geng, xin, ren, gui):
        rep.check("登记打击乐实物", a4.register_catalog()["ok"])
    t_ids = []
    for a4 in (geng, xin, ren, gui):
        r = a4.register_intent(["percussion"])
        rep.check(f"{a4.sid} 报名（{short(a4.item)}）", r["ok"], str(r))
        t_ids.append(a4.intent_id)
    mt = ex.match(t_ids, rep.rid("match-tie"))
    rep.check("4 人批次最大覆盖 4（两个二人环）", mt["coverage"] == 4 and len(mt["rings"]) == 2,
              str(mt.get("tie_key")))
    G, X, R, Gu = geng.item, xin.item, ren.item, gui.item
    pairing_keys = [
        (X, G, Gu, R),   # (庚,辛)(壬,癸)
        (R, Gu, G, X),   # (庚,壬)(辛,癸)
        (Gu, R, X, G),   # (庚,癸)(辛,壬)
    ]
    expected_recv = min(pairing_keys)
    actual_recv = tuple(mt["tie_key"][2])
    rep.say(f"  三种配对的换入编号序列（登记顺序 庚辛壬癸）:")
    for pk in pairing_keys:
        rep.say(f"    {pk}")
    rep.say(f"  服务选定序列: {actual_recv}")
    rep.check("三级字典序规则选出的方案 = 三种配对中字典序最小者",
              actual_recv == expected_recv, f"actual={actual_recv} expected={expected_recv}")
    # This tie batch's rings are also pending; cancel them cleanly by withdrawing
    # all four so they do not linger into later narrative (each withdraw kills
    # its ring and frees the others; the first withdraw invalidates the ring).
    for a4 in (geng, xin, ren, gui):
        a4.student.withdraw_exchange_intent(rep.rid("wd-tie"), a4.cred)

    # --------------------------------------------------------------- 3 confirm
    rep.section("3. 各环分别待确认；凭据视角只含自己的交出/换入；末份确认即换手")
    view_jia = jia.view_plan(ring2["plan_id"])["plan"]
    blob = json.dumps(view_jia, ensure_ascii=False)
    rep.check("甲的方案视图只含自己的交出/换入编号与品类",
              view_jia["give"]["instrument_id"] == jia.item
              and view_jia["receive"]["instrument_id"] == yi.item
              and view_jia["status"] == "PENDING")
    rep.check("参与人视图不含他人代号 tag / 意向 id / 签名 / 学生身份",
              yi.tag not in blob and ring2["members"][1]["intent_id"] not in blob
              and "sig" not in blob and "stu-" not in blob)
    c_jia = jia.confirm(ring2["plan_id"])
    rep.check("甲确认二人环（1/2，环仍待乙确认）",
              c_jia["ok"] and not c_jia["settled"] and c_jia["confirmed_count"] == 1)
    c_bing = bing.confirm(ring3["plan_id"])
    c_ding = ding.confirm(ring3["plan_id"])
    rep.check("丙、丁先后确认三人环（2/3，仍待戊）",
              c_bing["ok"] and c_ding["ok"] and c_ding["confirmed_count"] == 2)
    # Before the last confirm nobody's holding moved.
    snap = ex.admin_snapshot()
    rep.check("末份确认前所有人仍持有原实物（甲持甲物、丙持丙物）",
              snap["holdings"][jia.tag]["item_id"] == jia.item
              and snap["holdings"][bing.tag]["item_id"] == bing.item)
    borrow_wal_before = sum(1 for lk in w.all_lockers()
                            for e in lk.wal_bodies() if e.get("type") == "BORROW")
    pay_held_before = sum(1 for ds in w.payment._ledger["deposits"].values()
                          for d in ds if d["state"] == "HELD")

    c_yi = yi.confirm(ring2["plan_id"])  # 乙是二人环最后一人
    rep.check("乙的最后一份确认与模拟换手同事务办成 -> 二人环 SETTLED",
              c_yi["ok"] and c_yi["settled"] and c_yi["deal_id"], str(c_yi)[:400])
    snap = ex.admin_snapshot()
    rep.check("换手后甲手上变为乙的长笛、乙手上变为甲的小提琴",
              snap["holdings"][jia.tag]["item_id"] == yi.item
              and snap["holdings"][yi.tag]["item_id"] == jia.item
              and snap["plans"][ring2["plan_id"]]["status"] == "SETTLED")
    c_wu = wu.confirm(ring3["plan_id"])  # 戊是三人环最后一人
    rep.check("戊的末份确认办成三人轮换 -> 三人环 SETTLED",
              c_wu["ok"] and c_wu["settled"], str(c_wu)[:400])
    snap = ex.admin_snapshot()
    rep.check("三人轮换实物流向正确：丙得丁小号、丁得戊萨克斯、戊得丙单簧管",
              snap["holdings"][bing.tag]["item_id"] == ding.item
              and snap["holdings"][ding.tag]["item_id"] == wu.item
              and snap["holdings"][wu.tag]["item_id"] == bing.item)
    borrow_wal_after = sum(1 for lk in w.all_lockers()
                           for e in lk.wal_bodies() if e.get("type") == "BORROW")
    pay_held_after = sum(1 for ds in w.payment._ledger["deposits"].values()
                         for d in ds if d["state"] == "HELD")
    rep.check("互换全程不产生新开柜（BORROW WAL 数不变）",
              borrow_wal_before == borrow_wal_after,
              f"{borrow_wal_before} -> {borrow_wal_after}")
    rep.check("互换全程不产生押金收退（既有押金仍全部 HELD，付款端无回执退款）",
              pay_held_before == pay_held_after and w.payment.used_receipt_count() == 0,
              f"held {pay_held_before} -> {pay_held_after}, "
              f"used_receipts={w.payment.used_receipt_count()}")
    # 已成交方案事后查询仍得到该次结果。
    q = jia.view_plan(ring2["plan_id"])["plan"]
    rep.check("查询已成交方案仍返回原 SETTLED 结果与换入实物",
              q["status"] == "SETTLED" and q["receive"]["instrument_id"] == yi.item
              and q["deal_id"] == c_yi["deal_id"])
    # 成交消耗意向；甲可用换到手的长笛再次报名（这里演示接口受理，不强制再撮合）。
    re_reg = jia.register_intent(["violin"], rep.rid("reg-after-deal"))
    rep.check("成交消耗本环意向后，甲可用换到手的实物再次报名",
              re_reg["ok"] and re_reg["intent"]["offer_item_id"] == yi.item, str(re_reg))

    # --------------------------------------------------------------- 4 return
    rep.section("4. 按换到手的实物在开启互换的柜端正常归还：错件拒收、原记录保留、回执退原押金")
    wrong = jia.return_item(A, jia.item, rep.rid("ret-wrong"))
    rep.check("甲先尝试归还原来的小提琴（已不在自己手上/非当前应还）-> WRONG_RETURN_ITEM",
              wrong["reason"] == p.WRONG_RETURN_ITEM
              and wrong["expected_item_id"] == yi.item, str(wrong)[:300])
    ret_rid = rep.rid("ret-ok")
    ret_jia = jia.return_item(B, yi.item, ret_rid)  # 跨柜：甲原在 A 取，在 B 还
    rep.check("甲在柜 B 归还换到手的长笛（编号核对通过）-> 收件并签回执",
              ret_jia["ok"] and ret_jia["instrument_id"] == yi.item
              and ret_jia["original_instrument_id"] == jia.item, str(ret_jia)[:400])
    ledger_jia = w.issuer.get_record(jia.tag)
    rep.check("发放处原借用结清为 RETURNED，取货原始记录仍是甲的小提琴编号（保留）",
              ledger_jia["state"] == "RETURNED"
              and ledger_jia["borrow_event"]["instrument_id"] == jia.item
              and ledger_jia["return_event"]["instrument_id"] == yi.item
              and ledger_jia["return_event"]["original_instrument_id"] == jia.item)
    receipt_jia = ret_jia["receipt"]
    refund_jia = jia.student.refund_with_receipt(receipt_jia)
    rep.check("付款端仅凭甲本人提交的归还回执退还其原押金 ¥100",
              refund_jia["ok"] and refund_jia.get("amount") == 100, str(refund_jia))
    replay_refund = jia.student.refund_with_receipt(receipt_jia)
    rep.check("同一回执再次退款被拒（RECEIPT_REPLAY，恰好一次）",
              replay_refund["reason"] == p.RECEIPT_REPLAY)
    ret_replay = jia.return_item(B, yi.item, ret_rid)
    rep.check("归还响应丢失后用同一请求号重送 -> 取得原回执（同一 receipt_id，不再次收件）",
              ret_replay.get("replayed") is True
              and ret_replay["receipt"]["receipt_id"] == receipt_jia["receipt_id"])
    ret_conflict = B.return_item(jia.cred, w.issuer,
                                 presented_item_id=jia.item, request_id=ret_rid)
    rep.check("同一归还请求号改内容 -> REQUEST_ID_CONFLICT",
              ret_conflict["reason"] == p.REQUEST_ID_CONFLICT)
    # 三人环参与者丙也按换到手的小号归还并退款。
    ret_bing = bing.return_item(A, ding.item, rep.rid("ret-bing"))
    rep.check("丙归还三人轮换到手的小号并取得回执", ret_bing["ok"], str(ret_bing)[:300])
    rep.check("丙凭本人回执退回原押金",
              bing.student.refund_with_receipt(ret_bing["receipt"])["ok"])

    # --------------------------------------------------------------- 5 invalidation
    rep.section("5. 撤回 / 重报 / 归还 / 换周 使待确认方案失效；余留意向可再撮合")
    zi = Actor("stu-ex-zi", w, A, "violin", rep)
    chou = Actor("stu-ex-chou", w, B, "flute", rep)
    yin = Actor("stu-ex-yin", w, A, "violin", rep)
    for a in (zi, chou, yin):
        a.register_catalog()
    rz = zi.register_intent(["flute"]); rc = chou.register_intent(["violin"])
    mq = ex.match([zi.intent_id, chou.intent_id], rep.rid("m-q"))
    qid = mq["rings"][0]["plan_id"]
    zi.plan_id = chou.plan_id = qid
    rep.check("子丑二人环待确认方案 Q 已生成", mq["coverage"] == 2)
    c_chou_old = chou.confirm(qid, "req-demo-old-confirm")
    rep.check("丑先确认 Q（1/2）", c_chou_old["ok"] and c_chou_old["confirmed_count"] == 1)
    wd = zi.withdraw(rep.rid("wd-zi"))
    rep.check("子撤回意向 -> Q 立即失效（withdraw），丑的意向被释放回可撮合池",
              wd["ok"] and wd["invalidated_plans"][0]["plan_id"] == qid
              and chou.view_plan(qid)["plan"]["status"] == "INVALID"
              and chou.view_plan(qid)["plan"]["invalid_reason"] == "withdraw")
    stale = chou.confirm(qid, rep.rid("cfm-stale"))
    rep.check("旧方案上的确认（含旧确认记录）不能再促成交割",
              stale["reason"] == p.PLAN_INVALIDATED)
    ry = yin.register_intent(["flute"])
    m2 = ex.match([chou.intent_id, yin.intent_id], rep.rid("m-q2"))
    rep.check("丑（仍合资格）与寅的意向重新撮合出新环 Q2",
              m2["coverage"] == 2 and m2["rings"][0]["plan_id"] != qid, str(m2)[:400])
    q2 = m2["rings"][0]["plan_id"]
    chou.plan_id = yin.plan_id = q2
    fresh = chou.view_plan(q2)["plan"]
    rep.check("新方案不携带旧确认：丑在 Q2 中确认进度为 0/2",
              fresh["status"] == "PENDING" and fresh["confirmation_progress"] == {"confirmed": 0, "total": 2})
    chou.confirm(q2, rep.rid("cfm-q2-chou"))
    settle_q2 = yin.confirm(q2, rep.rid("cfm-q2-yin"))
    rep.check("Q2 各自重新确认后独立办成", settle_q2["settled"], str(settle_q2)[:300])

    # 归还触发失效：卯辰环待确认，卯把仍持有的原物归还 -> 环失效。
    mao = Actor("stu-ex-mao", w, A, "violin", rep)
    chen = Actor("stu-ex-chen", w, B, "flute", rep)
    mao.register_catalog(); chen.register_catalog()
    mao.register_intent(["flute"]); chen.register_intent(["violin"])
    mr = ex.match([mao.intent_id, chen.intent_id], rep.rid("m-r"))
    rid_r = mr["rings"][0]["plan_id"]
    ret_mao = mao.return_item(A, mao.item, rep.rid("ret-mao"))
    rep.check("待确认环中卯归还手上原物 -> 收件成功且该环因 returned 失效",
              ret_mao["ok"] and ret_mao["exchange"]["invalidated_plans"][0]["plan_id"] == rid_r
              and chen.view_plan(rid_r)["plan"]["invalid_reason"] == "returned",
              str(ret_mao)[:400])
    rep.check("卯的原借用结清、回执可退其原押金",
              mao.student.refund_with_receipt(ret_mao["receipt"])["ok"])
    rep.check("辰未受影响，仍持有自己的长笛且意向恢复 ACTIVE",
              ex.admin_snapshot()["holdings"][chen.tag]["item_id"] == chen.item
              and ex.admin_snapshot()["intents"][chen.intent_id]["status"] == "ACTIVE")

    # --------------------------------------------------------------- 6 idempotency/restart
    rep.section("6. 请求号幂等与重启恢复：重送同一操作取得原结果，同号改内容拒绝")
    si = Actor("stu-ex-si", w, A, "violin", rep)
    wu2 = Actor("stu-ex-wu2", w, B, "flute", rep)
    si.register_catalog(); wu2.register_catalog()
    reg_rid = "req-demo-idem-reg-si"
    rs1 = si.register_intent(["flute"], reg_rid)
    rep.check("巳用固定请求号登记意向", rs1["ok"], str(rs1))
    ex2 = w.restart_exchange()  # 模拟互换服务进程重启（从 exchange/ 磁盘重建）
    rep.say(f"  互换服务已从 {w.exchange.dir} 重启，内存状态全部由磁盘恢复。")
    rs2 = si.student.register_exchange_intent(["flute"], reg_rid, si.cred)
    rep.check("重启后重送同一登记请求号 -> 返回原意向 id（不产生第二份意向）",
              rs2.get("replayed") is True and rs2["intent"]["intent_id"] == rs1["intent"]["intent_id"])
    conflict = ex2.call({"op": "register_intent", "request_id": reg_rid,
                         "credential": si.cred, "want_categories": ["violin"]})
    rep.check("同一请求号改内容 -> REQUEST_ID_CONFLICT",
              conflict["reason"] == p.REQUEST_ID_CONFLICT)
    rw = wu2.register_intent(["violin"], "req-demo-idem-reg-wu")
    mi = ex2.match([rs1["intent"]["intent_id"], rw["intent"]["intent_id"]],
                   "req-demo-idem-match")
    pid_i = mi["rings"][0]["plan_id"]
    si.confirm(pid_i, "req-demo-idem-c-si")
    last_i = wu2.confirm(pid_i, "req-demo-idem-c-wu")
    rep.check("幂等对二人环末份确认同样生效并完成交割", last_i["settled"], str(last_i)[:200])
    deal_i = last_i["deal_id"]
    ex3 = w.restart_exchange()
    replay_c = ex3.confirm_plan(wu2.cred, pid_i, "req-demo-idem-c-wu")
    rep.check("再次重启后重送末份确认 -> 取得原交割结果，不二次换手",
              replay_c.get("replayed") is True and replay_c["deal_id"] == deal_i
              and replay_c["settled"])
    settled_events = [e for e in ex3.event_bodies()
                      if e.get("type") == "PLAN_SETTLED" and e.get("plan_id") == pid_i]
    rep.check("事件日志中该环恰好一条 PLAN_SETTLED", len(settled_events) == 1)

    # --------------------------------------------------------------- 7 week rollover
    rep.section("7. 本周结束：待确认方案失效；旧意向不再可撮合；新周凭据可继续")
    wei = Actor("stu-ex-wei", w, A, "violin", rep)
    shen = Actor("stu-ex-shen", w, B, "flute", rep)
    wei.register_catalog(); shen.register_catalog()
    wei.register_intent(["flute"], rep.rid("reg-wei"))
    shen.register_intent(["violin"], rep.rid("reg-shen"))
    mw = ex3.match([wei.intent_id, shen.intent_id], rep.rid("m-week"))
    pid_w = mw["rings"][0]["plan_id"]
    w.clock.advance_week()
    rep.say(f"  模拟时钟推进到 {w.clock.label()}")
    roll = w.exchange.call({"op": "rollover_week", "request_id": rep.rid("roll")})
    rep.check("换周操作使待确认环失效（week_end），旧意向标记 EXPIRED",
              roll["ok"] and roll["invalidated_plans"][0]["plan_id"] == pid_w
              and w.exchange.admin_snapshot()["plans"][pid_w]["invalid_reason"] == "week_end",
              str(roll)[:300])
    old_match = w.exchange.match([wei.intent_id], rep.rid("m-old-week"))
    rep.check("旧周意向在新周撮合中被过滤（无环）",
              old_match["rings"] == [] and old_match["eligible_count"] == 0)
    you = Student("stu-ex-you", w)
    pay_you = you.pay_deposit(100, week=w.clock.week)
    cred_you = you.fetch_weekly_credential()["credential"]
    open_you = you.borrow_at(A, cred_you)
    rep.check("新周学生交押金、领第 2 周匿名凭据并开柜领到乐器",
              pay_you["ok"] and open_you["ok"], str(open_you)[:200])
    item_you = open_you["instrument_id"]
    w.exchange.register_catalog([{"instrument_id": item_you, "category": "violin"}],
                                request_id=rep.rid("cat-you"))
    r_you = you.register_exchange_intent(["flute"], rep.rid("reg-you"), cred_you)
    rep.check("新周凭据在互换服务正常报名（服务跨周持续可用）", r_you["ok"], str(r_you))

    # --------------------------------------------------------------- 8 boundary
    rep.section("8. 信任边界与三方核账巡检")
    ex_blob = b"".join(f.read_bytes() for f in w.exchange.dir.rglob("*") if f.is_file())
    leak = [needle for needle in (b"stu-", b"student_id", b"payment_token", b"deposit")
            if needle in ex_blob]
    rep.check("互换服务磁盘存储无 student_id/押金/支付令牌（仅 tag、实物编号、意向、方案）",
              not leak, f"hits={leak}")
    boundary_checks = inspect_boundary(w)
    failed_bc = [c for c in boundary_checks if not c["ok"]]
    for bc in boundary_checks:
        rep.check(bc["name"], bc["ok"], json.dumps(bc["detail"], ensure_ascii=False)[:300] if not bc["ok"] else "")
    audit = cross_audit(w)
    rep.check("三方核账仍然一致（claims == 柜端 WAL == 发放处匿名台账）",
              audit["ok"], json.dumps([c for c in audit["checks"] if not c["ok"]], ensure_ascii=False)[:500])
    rep.say("  边界要点: 互换后端只凭本周匿名凭据验签识别 tag；方案对参与人只投影")
    rep.say("  自己的 give/receive；撮合后端的完整环视图仅留在学校可信运营侧；")
    rep.say("  付款端源码与台账仍不导入/不枚举借用与互换名单，只认学生本人提交的柜端回执。")

    # --------------------------------------------------------------- summary
    rep.section("演示结论")
    rep.say(f"  执行检查项 {rep.checks} 个，失败 {len(rep.failures)} 个。")
    if rep.failures:
        for name, detail in rep.failures:
            rep.say(f"  FAILED: {name} :: {detail}")
        print("\n❌ 互换演示存在未通过的不变量。")
        return 1
    print(f"\n🎉 {SUCCESS_MARK}：二人/三人闭环撮合与确定性排序、分环确认与末份确认即换手、")
    print("   成交后按换入实物归还与原押金回执退款、四类失效与再撮合、请求号幂等/重启、")
    print("   换周失效、无新开柜/无押金动账、参与人隐私投影与信任边界巡检全部成立。")
    print(SUCCESS_MARK)
    return 0


if __name__ == "__main__":
    sys.exit(run())
