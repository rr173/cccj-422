#!/usr/bin/env python3
"""社区学校匿名借用小乐器 —— 端到端模拟演示。

运行：  python3 run_demo.py
仅使用 Python 标准库（Ed25519 为内置 RFC 8032 实现，已与 OpenSSL 互验）。
脚本会在临时目录中启动全部角色（发放处、付款端、在线校验服务、两个独立
取货柜、若干学生），按时间顺序完整演示：

  1. 押金 -> 每周匿名凭据（发放处知道身份，柜端只看到证明/周/代号）
  2. 两柜并行接受不同凭据；同一凭据双柜竞抢恰好开柜一次
  3. 开柜后掉线、柜机崩溃重启、WAL/outbox 补送与三方核账
  4. 跨柜归还 -> 柜端签名回执 -> 学生本人到付款端退款（回执防重放）
  5. 临时取消保证金：未用票同步吊销后两柜皆无效；
     已开柜的被撤凭据仍保留“本周曾领/待归还”匿名记录并可归还退款
  6. 进入第 2 周：跨周代号独立随机，旧周凭据无法对照出同一人
  7. 自定义信任边界字段巡检

只模拟开柜（状态/日志/签名），不驱动任何真实硬件。
"""

from __future__ import annotations

import json
import sys
import threading
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from anonlocker import protocol as p  # noqa: E402
from anonlocker.audit import cross_audit  # noqa: E402
from anonlocker.boundary import inspect_boundary  # noqa: E402
from anonlocker.student import Student  # noqa: E402
from anonlocker.world import build_world  # noqa: E402


def short(value: str, keep: int = 18) -> str:
    if value is None:
        return "-"
    s = str(value)
    return s if len(s) <= keep else s[:keep] + "…"


def jsonish(obj) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)[:700]
    except Exception:
        return str(obj)[:700]


class Reporter:
    def __init__(self):
        self.failures = []
        self.checks = 0

    def section(self, title: str) -> None:
        print("\n" + "=" * 78)
        print(f"  {title}")
        print("=" * 78)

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


def run() -> int:
    rep = Reporter()
    tmp_root = Path(tempfile.mkdtemp(prefix="anonlocker_demo_"))
    w = build_world(tmp_root)
    A, B = w.lockers[p.LOCKER_A], w.lockers[p.LOCKER_B]
    rep.say(f"模拟世界状态目录: {w.root}")
    rep.say("角色与密钥: 发放处 Ed25519 签发密钥; 校验服务 Ed25519 裁决密钥;")
    rep.say("           取货柜 A/B 各自 Ed25519 密钥; 付款端仅登记 A/B 验签公钥。")

    # ------------------------------------------------------------------ 1
    rep.section("1. 交押金、领取本周匿名凭据（发放处知道身份，柜端只见匿名字段）")
    alice = Student("stu-alice", w, name="Alice")
    pay = alice.pay_deposit(100)
    rep.check("Alice 押金 ¥100 到账（付款端台账 HELD）", pay["ok"], str(pay))
    issued_a1 = alice.fetch_weekly_credential()
    rep.check("发放处核验押金且本周未发过凭据 -> 签发 C1", issued_a1["ok"], str(issued_a1))
    c1 = issued_a1["credential"]
    body_c1 = {k: v for k, v in c1.items() if k != "sig"}
    rep.say(f"  C1 明文字段: kind={body_c1['kind']} week={body_c1['week']} "
            f"cred_id={short(body_c1['cred_id'], 22)} tag(本周防双领代号)={body_c1['tag']}")
    rep.say(f"  C1 签发签名(Ed25519, 发放处私钥): {short(c1['sig'], 24)}…")
    rep.say("  柜端/核验服务验签后只能看到: 证明有效、week=1、tag 代号；看不到 stu-alice。")
    rep.say(f"  发放处内部身份映射(仅其可信域): stu-alice -> {body_c1['tag']}")

    bob = Student("stu-bob", w, name="Bob")
    bob.pay_deposit(100)
    c2 = bob.fetch_weekly_credential()["credential"]
    carol = Student("stu-carol", w, name="Carol")
    carol.pay_deposit(100)
    c3 = carol.fetch_weekly_credential()["credential"]
    dave = Student("stu-dave", w, name="Dave")
    dave.pay_deposit(100)
    c4 = dave.fetch_weekly_credential()["credential"]
    erin = Student("stu-erin", w, name="Erin")
    erin.pay_deposit(100)
    c6 = erin.fetch_weekly_credential()["credential"]

    # ------------------------------------------------------------------ 2
    rep.section("2. 两柜并行接受不同凭据；同一凭据双柜竞抢至多开柜一次")
    barrier_diff = threading.Barrier(2)
    diff_results = []

    def diff_worker(student, cred, locker):
        diff_results.append(student.borrow_at(locker, cred, barrier=barrier_diff))

    t1 = threading.Thread(target=diff_worker, args=(alice, c1, A))
    t2 = threading.Thread(target=diff_worker, args=(bob, c2, B))
    t1.start(); t2.start(); t1.join(30); t2.join(30)
    rep.check("Alice 的 C1 在柜 A 开柜成功（模拟开柜）",
              any(r.get("ok") and r.get("locker_id") == p.LOCKER_A for r in diff_results),
              str(diff_results))
    rep.check("Bob 的 C2 在柜 B 并行开柜成功（不同凭据互不阻塞）",
              any(r.get("ok") and r.get("locker_id") == p.LOCKER_B for r in diff_results),
              str(diff_results))
    rep.say(f"  开柜结果: A 出乐器 {next(r['instrument_id'] for r in diff_results if r.get('locker_id') == p.LOCKER_A)}; "
            f"B 出乐器 {next(r['instrument_id'] for r in diff_results if r.get('locker_id') == p.LOCKER_B)}")

    race_outcomes = []
    race_barrier = threading.Barrier(2)

    def race_worker(locker):
        race_outcomes.append(locker.borrow(c3, w.verifier, w.issuer, barrier=race_barrier))

    rt1 = threading.Thread(target=race_worker, args=(A,))
    rt2 = threading.Thread(target=race_worker, args=(B,))
    rt1.start(); rt2.start(); rt1.join(30); rt2.join(30)
    wins = [r for r in race_outcomes if r.get("opened")]
    loses = [r for r in race_outcomes if not r.get("ok")]
    rep.check("Carol 的 C3 同时送 A/B 竞抢 -> 恰好一个柜完成实际开柜",
              len(wins) == 1, str(race_outcomes))
    rep.check("落败柜收到 DOUBLE_SPEND 裁决且未开柜",
              any(r.get("reason") == p.DOUBLE_SPEND for r in loses), str(loses))
    carol_winner = wins[0]["locker_id"]
    rep.say(f"  C3 获胜柜: {carol_winner}; claim_id={short(wins[0]['claim_id'], 20)}; "
            f"tag={wins[0]['tag']}")
    replay_c3 = (B if carol_winner == p.LOCKER_A else A).borrow(
        c3, w.verifier, w.issuer)
    rep.check("C3 稍后在另一柜再次出示仍被拒绝（同一凭据至多开一次）",
              not replay_c3["ok"] and replay_c3["reason"] == p.DOUBLE_SPEND, str(replay_c3))
    rep.check("核验服务中 C3 的 tag 只有一条 claim（CAS 生效）",
              len([c for c in w.verifier.all_claims().values() if c["tag"] == wins[0]["tag"]]) == 1)

    # ------------------------------------------------------------------ 3
    rep.section("3. 开柜后掉线 -> 柜机崩溃重启 -> WAL/outbox 补送 -> 两柜核账")
    w.links[p.LOCKER_A].set_online(False)  # A -> 发放处 链路断开
    dave_open = dave.borrow_at(A, c4)
    rep.check("Dave 的 C4 在 A 已完成模拟开柜（裁决先行、开柜事实先落盘）",
              dave_open["ok"], str(dave_open))
    rep.check("开柜事实已入 A 的 WAL/outbox，但送发放处的消息因掉线滞留",
              dave_open["delivery"]["still_pending"] == [dave_open["event_id"]],
              jsonish(dave_open["delivery"]))
    A.crash()
    A2 = w.restart_locker(p.LOCKER_A)
    rep.check("柜 A 系统重启后从磁盘 WAL 恢复已领事实与待发 outbox",
              any(e["event_id"] == dave_open["event_id"] for e in A2.wal)
              and dave_open["event_id"] in A2.pending)
    w.links[p.LOCKER_A].set_online(True)  # 链路恢复
    report_a = A2.reconcile(w.issuer, w.verifier)
    rep.check("柜 A 重启核账：补送事件、与 Verifier claim 逐条一致",
              report_a["ok"] and dave_open["event_id"] in report_a["flush"]["delivered"],
              jsonish(report_a))
    B2 = w.restart_locker(p.LOCKER_B)
    report_b = B2.reconcile(w.issuer, w.verifier)
    rep.check("柜 B 重启后同样完成核账", report_b["ok"], jsonish(report_b))
    # From here on the restarted instances are the live cabinets.
    A, B = A2, B2
    audit = cross_audit(w)
    rep.check("三方核账一致（Verifier claims == 柜端 WAL 开柜事实 == 发放处匿名台账）",
              audit["ok"], jsonish([c for c in audit["checks"] if not c["ok"]]))
    rep.say(f"  核账计数: claims={audit['claim_count']} 个代号, "
            f"WAL 开柜代号={audit['borrow_tag_count']}, 匿名台账记录={audit['anonymous_record_count']}")

    # ------------------------------------------------------------------ 4
    rep.section("4. 跨柜归还 -> 柜端签名回执 -> 学生本人到付款端退款")
    ret_alice = alice.return_at(B, c1)  # 从 A 借、在 B 还（两柜独立但台账共享）
    rep.check("Alice 在柜 B 归还 C1 对应乐器成功（跨柜归还）", ret_alice["ok"], str(ret_alice))
    receipt_a = ret_alice["receipt"]
    rep.say(f"  柜 B 签发归还回执: receipt_id={receipt_a['receipt_id']} "
            f"locker={receipt_a['locker_id']} tag={receipt_a['tag']}")
    refund_alice = alice.refund_with_receipt(receipt_a)
    rep.check("付款端验柜端签名 + 校验回执未重放 -> 向 Alice 退 ¥100",
              refund_alice["ok"] and refund_alice.get("amount") == 100, str(refund_alice))
    replay_alice = alice.refund_with_receipt(receipt_a)
    rep.check("同一回执第二次提交被拒（RECEIPT_REPLAY，退款恰好一次）",
              replay_alice["reason"] == p.RECEIPT_REPLAY, str(replay_alice))

    ret_bob = bob.return_at(A, c2)
    rep.check("Bob 在柜 A 归还并取得 A 签名回执", ret_bob["ok"], str(ret_bob))
    rep.check("Bob 凭回执退款成功", bob.refund_with_receipt(ret_bob["receipt"])["ok"])

    carol_locker = w.lockers[carol_winner]
    ret_carol = carol.return_at(carol_locker, c3)
    rep.check("Carol 在获胜柜归还 C3 乐器并取得回执", ret_carol["ok"], str(ret_carol))
    rep.check("Carol 凭回执退款成功", carol.refund_with_receipt(ret_carol["receipt"])["ok"])
    rep.check("付款端只记录学生主动提交的 3 张回执，无借用名单枚举能力",
              w.payment.used_receipt_count() == 3, f"used={w.payment.used_receipt_count()}")

    # ------------------------------------------------------------------ 5
    rep.section("5. 临时取消保证金：同步吊销；未用票两柜皆无效，已开柜票保留匿名记录")
    # 5a. Erin 的凭据尚未开柜：取消后原票在 A/B 都必须无效。
    cancel_erin = erin.cancel_deposit()
    rep.check("Erin 取消明确成功（吊销纪元持久化到校验服务后才返回成功）",
              cancel_erin["ok"] and cancel_erin["revocation_published"]["durable"],
              jsonish(cancel_erin))
    r_e_a = A.borrow(c6, w.verifier, w.issuer)
    r_e_b = B.borrow(c6, w.verifier, w.issuer)
    rep.check("取消成功后 Erin 的原票 C6 拿到柜 A -> REVOKED 无效",
              r_e_a["reason"] == p.REVOKED, str(r_e_a))
    rep.check("同一原票拿到柜 B -> REVOKED 无效（两柜一致）",
              r_e_b["reason"] == p.REVOKED, str(r_e_b))
    rep.check("Erin 无在借记录 -> 取消路径直接退还押金（无需回执）",
              cancel_erin["payment"].get("refund", {}).get("reason") == "deposit_cancellation",
              jsonish(cancel_erin["payment"]))

    # 5b. Dave 的 C4 确已开柜且尚未归还：吊销不删除借还记录。
    cancel_dave = dave.cancel_deposit()
    rep.check("Dave 取消成功，系统识别其有一张已开柜未还凭据",
              cancel_dave["ok"] and dave_open["tag"] in cancel_dave["pending_return_tags"],
              jsonish(cancel_dave))
    dave_record = w.issuer.get_record(dave_open["tag"])
    rep.check("被撤凭据确已开柜 -> 发放处匿名台账仍保留『本周曾领 + 仍待归还』",
              dave_record is not None and dave_record["state"] == "BORROWED"
              and dave_record["week"] == 1 and dave_record["borrow_locker"] == p.LOCKER_A,
              jsonish(dave_record))
    dave_reuse = A.borrow(c4, w.verifier, w.issuer)
    rep.check("Dave 的原票取消后再拿去开柜 -> REVOKED 无效（吊销检查先于双花）",
              dave_reuse["reason"] == p.REVOKED, str(dave_reuse))
    ret_dave = dave.return_at(B, c4)  # 归还只查匿名台账，不查吊销列表
    rep.check("Dave 归还被撤凭据对应的乐器仍被受理（匿名记录驱动归还）",
              ret_dave["ok"], str(ret_dave))
    dave_record2 = w.issuer.get_record(dave_open["tag"])
    rep.check("归还后匿名记录状态变为 RETURNED", dave_record2["state"] == "RETURNED")
    refund_dave = dave.refund_with_receipt(ret_dave["receipt"])
    rep.check("Dave 凭归还回执拿回押金（曾领一旦归还即结算，不多付）",
              refund_dave["ok"] and refund_dave["amount"] == 100, str(refund_dave))
    rep.check("Dave 回执重放被拒（退款恰好一次）",
              dave.refund_with_receipt(ret_dave["receipt"])["reason"] == p.RECEIPT_REPLAY)

    audit_final = cross_audit(w)
    rep.check("取消/归还全部结束后三方核账仍然一致", audit_final["ok"],
              jsonish([c for c in audit_final["checks"] if not c["ok"]]))

    # ------------------------------------------------------------------ 6
    rep.section("6. 进入第 2 周：跨周代号不可对照出同一人")
    w.clock.advance_week()
    rep.say(f"  模拟时钟推进到 {w.clock.label()}")
    pay_a2 = alice.pay_deposit(100, week=2)
    rep.check("Alice 上周已归还退款，本周可重新交押金（不会多付/重复冻结）",
              pay_a2["ok"], str(pay_a2))
    c5 = alice.fetch_weekly_credential()["credential"]
    body_c5 = {k: v for k, v in c5.items() if k != "sig"}
    rep.say(f"  第1周代号 τ1 = {body_c1['tag']}")
    rep.say(f"  第2周代号 τ5 = {body_c5['tag']}")
    rep.check("两周代号/凭据 id 均为独立随机值，无确定性派生关系",
              body_c1["tag"] != body_c5["tag"] and body_c1["cred_id"] != body_c5["cred_id"])
    old_week_use = A.borrow(c1, w.verifier, w.issuer)
    rep.check("旧周原票在新周无法开柜（WEEK_MISMATCH，限本周一件）",
              old_week_use["reason"] == p.WEEK_MISMATCH, str(old_week_use))
    rep.say("  攻击视角：只持有两柜 WAL + 核验服务 claims + 吊销列表时，")
    rep.say("  数据中没有 student_id，τ1 与 τ5 之间不存在任何可连接字段。")

    # ------------------------------------------------------------------ 7
    rep.section("7. 自定义信任边界：付款 / 核验 / 柜端 实际可见字段巡检")
    boundary_checks = inspect_boundary(w)
    for bc in boundary_checks:
        rep.check(bc["name"], bc["ok"],
                  jsonish(bc["detail"]) if not bc["ok"] else "")
    rep.say("\n  字段边界摘要（详见 docs/TRUST_BOUNDARY.md）:")
    rep.say("  • 付款端 Payment : student_id、支付令牌、押金金额/状态、deposit_id；")
    rep.say("                     仅在学生主动提交时见到回执字段(receipt_id/locker/week/tag/event_id/签名)。")
    rep.say("  • 核验服务 Verifier: cred_id/week/tag + 凭据 Issuer 签名 + 请求柜 locker_id +")
    rep.say("                     claim 状态 + 吊销纪元；磁盘中无任何 student_id/押金字段。")
    rep.say("  • 柜端 Locker A/B : 凭据验签结果、week、本周 tag 代号、Verifier 裁决、")
    rep.say("                     自己的 WAL/柜态/回执；无 student_id、无押金、无跨周关联密钥。")
    rep.say("  • 发放处 Issuer   : 唯一持有 student_id↔tag 映射与押金状态（学校可信根），")
    rep.say("                     并维护 tag 维度的匿名借还台账与签名吊销列表。")

    rep.section("演示结论")
    rep.say(f"  执行检查项 {rep.checks} 个，失败 {len(rep.failures)} 个。")
    if rep.failures:
        for name, detail in rep.failures:
            rep.say(f"  FAILED: {name} :: {detail}")
        print("\n❌ 演示存在未通过的不变量。")
        return 1
    print("\n🎉 全部不变量检查通过：匿名性、每周一件、跨周不可关联、")
    print("   双柜并行与恰好一次开柜、掉线重启核账、同步吊销、吊销后记录保留、")
    print("   回执退款与防重放、付款端不可枚举借用名单、信任边界字段隔离。")
    print("全部不变量检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(run())
