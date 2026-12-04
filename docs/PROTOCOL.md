# 协议设计与不变量论证

本文档描述模拟系统的密码学消息、状态机与并发/故障论证。代码是可执行的权威
实现；本文与 `tests/test_system.py` 的用例一一对应。

## 1. 密码学底座

- 签名：Ed25519（RFC 8032），`anonlocker/ed25519.py` 纯标准库实现。
  - RFC 8032 TEST 1/2 的种子→公钥→签名**逐字节一致**（`TestEd25519Vectors`）；
  - 与系统 OpenSSL 3 `pkeyutl -rawin` 双向互验通过（有 `openssl` 时自动运行）；
  - 密钥为 32 字节种子，公钥/签名均以 hex 传输；`KeyPair.sign/verify` 接口与
    `cryptography.hazmat.primitives.asymmetric.ed25519` 同构，可直接替换。
- 规范化编码：`canonical(obj) = json.dumps(obj, sort_keys=True, separators=(",",":"),
  ensure_ascii=False).encode()`。
- 信封：`seal(body, kp) = {**body, "sig": hex(kp.sign(canonical(body)))}`；
  `open_seal(env, pub_hex)` 剔除 `sig` 后验签，失败返回 `None`（不抛异常）。
- 随机数：`secrets.token_hex`（CSPRNG）；所有 id 带语义前缀（`cred- / tg- /
  clm- / ev- / rcp- / dep- / paytok- / cancel- / nonce-`）。
- 持久化：JSON 原子写（同目录 temp + `os.replace` + fsync）；事件用 append-only
  JSONL（每行一条，flush+fsync）。

## 2. 消息格式（均为签名信封）

### 2.1 匿名周凭据 C（发放处 → 学生 → 柜端/核验）

```json
{
  "kind": "anon_credential", "v": 1, "issuer": "issuer-main",
  "cred_id": "cred-<32hex>",          // 凭据唯一 id
  "week": 1,                          // 模拟周号（当周有效）
  "tag": "tg-<32hex>",                // ★ 本周防双领代号，每学生每周独立随机
  "issued_at": 1796385600,
  "sig": "<128hex 发放处 Ed25519 签名>"
}
```

发放处同时在 `issuer_registry.json.issues[]` 记录
`{cred_id, student_id, week, tag, deposit_id, issued_at, state}`——这是唯一的
身份↔代号映射。

签发前置条件（`Issuer.issue_credential`，全部在发放处锁内）：

1. 学生已注册且未被取消；
2. `Payment.deposit_status(sid) == HELD`（押金已交且未结算）；
3. 该 `student_id` 在当前 `clock.week` 没有任何 issue 记录（**每周一件**）。

### 2.2 吊销列表 RL（发放处 → 核验服务，同步）

```json
{
  "kind": "revocation_list", "v": 1, "issuer": "issuer-main",
  "epoch": 2,                         // 单调递增，旧纪元被拒
  "week": 1, "reason": "desk_cancellation",
  "cancellation_id": "cancel-<32hex>",
  "revoked_tags": ["tg-..."],         // ★ 全局累积集合（排序）
  "issued_at": 1796385600,
  "sig": "<发放处签名>"
}
```

语义：每次取消把该生全部 tag 并入**全局累积吊销集**后签名发布；Verifier 校验
签名与纪元单调性，并把新旧 tag **并集前滚**存储，任何新纪元都不可能让旧吊销
复活。`publish_revocation_list` 持久化成功才返回；`Issuer.cancel_student` 只有
拿到该 ack 后才把学生置为 cancelled 并返回成功——这就是“取消明确成功后原票
在任何柜无效”的同步保证（柜端热路径每次认领都实时查 Verifier）。

### 2.3 认领请求/应答（柜 ↔ 核验服务）

请求（柜私钥签名，内嵌凭据）：

```json
{ "kind": "claim_request", "locker_id": "locker-a", "ts": ...,
  "nonce": "...", "credential": { ...C... }, "sig": "<柜A签名>" }
```

Verifier 处理（`Verifier.claim`，单锁内线性化）：

1. 按 `locker_id` 取柜公钥验请求签名（未知柜 → `UNKNOWN_LOCKER/BAD_SIGNATURE`）；
2. 用发放处公钥验 C 签名与类型（→ `BAD_CREDENTIAL`）；
3. `C.week == clock.week`（→ `WEEK_MISMATCH`）；
4. `C.tag ∈ revoked_tags`（→ `REVOKED`，带 epoch）；
5. **CAS**：`claims` 中无此 tag → 写入
   `{claim_id, tag, cred_id, week, locker_id, ts, status:"CLAIMED",
   revocation_epoch}` 并原子落盘，返回用 Verifier 私钥签名的 `claim_ack`；
   已存在 → 返回 `DOUBLE_SPEND` 与既有 claim（不写、不开柜）。

应答 ack 体：`{kind:"claim_ack", claim_id, tag, cred_id, week, locker_id,
revocation_epoch, ts}` + Verifier 签名；柜端用 Verifier 公钥验签后才开柜。

> 部署映射：`Verifier.claim` 就是一个 HTTP RPC（POST 签名信封）；本模拟用线程安全
> 单例 + 原子文件表建模“共同在线校验服务”。两柜是不同进程/主机时，把锁内
> `dict` CAS 换成数据库唯一约束/`INSERT ... ON CONFLICT` 或共识即可，报文不变。

### 2.4 柜端生命周期事件（柜 → 发放处，WAL + outbox）

BORROW（开柜后）：

```json
{ "kind":"locker_event", "event_id":"ev-...", "type":"BORROW",
  "locker_id":"locker-a", "week":1, "tag":"tg-...", "ts":...,
  "claim_id":"clm-...", "cred_id":"cred-...",
  "instrument_id":"inst-locker-a-00", "slot_id":"slot-00",
  "sig":"<柜A签名>" }
```

RETURN（归还受理后）：同构，`type:"RETURN"`，带 `claim_id`、
`instrument_id`、`borrow_locker`（可能与 `locker_id` 不同=跨柜归还）。

- 事件先 `append_jsonl(wal.jsonl)`（fsync）并把 `event_id` 加入 `outbox.json`
  待发集合，然后才尝试经 `SimLink` 调 `Issuer.receive_event`；
- Issuer 用注册的柜公钥验签，按 `event_id` 去重（重放返回 `dedup:true`），
  追加 `events.jsonl`，并更新 tag 维度台账：
  - BORROW：`{tag, week, state:"BORROWED", claim_id, borrow_locker, borrow_event,
    return_event:null}`（已存在则不覆盖首事实）；
  - RETURN：要求记录存在且未归还，置 `state:"RETURNED"`、`return_event`。

### 2.5 归还回执（柜 → 学生 → 付款端）

```json
{ "kind":"return_receipt", "receipt_id":"rcp-...", "locker_id":"locker-b",
  "week":1, "tag":"tg-...", "event_id":"ev-...(RETURN)",
  "instrument_id":"inst-...", "ts":..., "sig":"<受理柜签名>" }
```

Payment 预置柜 A/B 公钥；`refund_for_return(sid, payment_token, receipt)`：
验支付令牌归属 → 按 `receipt.locker_id` 取公钥验回执 → 校验 `receipt_id` 未在
`used_receipts` → 校验该生令牌对应押金仍 `HELD` → 登记回执、把押金置
`REFUNDED`（`reason:"return_receipt", ref_id:receipt_id`）。任一失败返回原因码且
不产生退款；成功后同回执重放 → `RECEIPT_REPLAY`。

## 3. 状态机

### 3.1 凭据/代号 `tag`（核验服务视角）

```
                 issue (Issuer)
   (不存在) ───────────────────────► ISSUED(凭据在学生手中)
                                        │
            claim CAS 成功（当周、未吊销）│  claim CAS 失败
                 ┌──────────────────────┼──────────────────────┐
                 ▼                      ▼                      ▼
            CLAIMED/已开柜        DOUBLE_SPEND(已有claim)  REVOKED(吊销集)
                 │ （claim 记录永久保留）
                 ▼
        发放处台账 BORROWED（本周曾领/待归还）
                 │ RETURN 事件（任意柜受理）
                 ▼
             RETURNED（匿名记录永久保留）

   任意时刻取消：tag 被加入吊销列表 epoch E。
   - 未 claim 的 tag：之后 claim 一律 REVOKED；
   - 已 CLAIMED/BORROWED 的 tag：开柜事实与台账不受影响，归还照常；
   - 跨周：凭据 week 不匹配，任何开柜尝试 WEEK_MISMATCH（记录仍可归还）。
```

### 3.2 押金（Payment 视角，每个学生可按周期有多笔，但同时至多一笔 HELD）

```
 pay_deposit            取消且无在借            归还回执退款
  (无 HELD) ──► HELD ───────────────► REFUNDED(cancel:<id>)
                  │
                  │ 取消时有 BORROWED 未还
                  │ （取消成功但押金保留）
                  └──────────────────────► HELD ──回执──► REFUNDED(rcp:<id>)
```

`pay_deposit` 在存在 HELD 时返回 `DEPOSIT_ALREADY_HELD`，从机制上杜绝重复冻结/
多付；退款路径幂等（取消按 `cancellation_id` 去重，回执按 `receipt_id` 去重）。
上一周期 `REFUNDED` 后下一周期可重新交押金（演示第 6 节 Alice 第 2 周）。

## 4. 并发与故障论证

### 4.1 双柜并行 + 同票竞抢（恰好一次开柜）

- 两个柜是独立线程/进程，对同一 tag 的认领都进入 Verifier 的同一把锁；
  检查“tag 是否存在/是否吊销”与写入 claim 在同一临界区，且 claim 落盘后才返回
  ack。因此并发下 CAS 是线性化的：恰好一个请求拿到成功 ack；另一个拿到
  `DOUBLE_SPEND`。
- 柜端**只有在收到并验证成功 ack 后**才执行模拟开柜与 WAL 落事件；失败路径不产生
  任何开柜事实。测试用 `threading.Barrier(2)` 把两线程同步到认领前，并对同一凭据
  重复 12 轮（`test_same_credential_race_exactly_one_open`），每轮断言：恰一个
  opened、Verifier 一条 claim、两柜 WAL 合计恰一条 BORROW、后续顺序重试被拒；
  另有 6 个不同凭据 6 线程（每柜 3）并行全部成功。

### 4.2 开柜与送消息之间掉线 / 柜机重启

- 开柜完成的标志是柜端把 BORROW 事件 fsync 进本地 WAL 并更新柜态；发送发放处是
  之后的 best-effort outbox 投递。链路断开时事件保留在 `wal.jsonl` 与
  `outbox.json`（`SimLink` 抛 `LinkDown`，`flush_outbox` 记录错误并保留 pending）。
- “崩溃”模拟为丢弃内存对象；`Locker.restart` 从 `key.json/wal.jsonl/outbox.json/
  cabinet.json` 重建同一柜身份与全部事实。恢复链路后 `reconcile`：
  1. 顺序重放 pending 事件（Issuer 按 `event_id` 幂等去重）；
  2. 每条 BORROW 与 Verifier claim 比对 `claim_id/locker_id`；
  3. 确认 Issuer 已收到每个事件；
  全部满足才返回 `ok:true`。
- `audit.cross_audit` 再做三方交叉：每个 Verifier claim 恰对应认领柜 WAL 中一条
  BORROW；每条 WAL BORROW 都有 claim；同一 tag 不会出现在两个柜的 WAL；RETURN
  与台账状态一致。`test_offline_after_open_crash_restart_reconciles` 与
  `test_both_lockers_restart_after_activity` 覆盖 A/B 两柜重启核账；
  `test_outbox_replay_is_idempotent` 证明重复补送不产生重复事件。

### 4.3 取消与使用的竞态

吊销发布与 claim 共用 Verifier 同一把锁，二者线性化：

- 吊销先提交 → 该 tag 之后的 claim 见 `REVOKED`（即使 tag 已被……不，未 claim）；
- claim 先提交 → 开柜成立；之后取消把该 tag 加入吊销列表，台账记录保留，
  归还路径不经过吊销检查。两种顺序都满足题目两条看似冲突的要求。
- 取消操作在 Verifier 持久化新 epoch 之后才报成功；因此不存在“学生已看到取消
  成功但柜端仍能开旧票”的窗口（在本模拟的单一在线协调服务模型内）。

## 5. 威胁模型与假设

| 对手/故障 | 对策（本实现） | 残留风险/演进 |
|---|---|---|
| 柜端想重复开同一票 | Verifier tag CAS + claim 持久化；柜端无法绕过 | 真实部署需 Verifier 高可用与数据库唯一约束 |
| 两个柜同时抢同一票 | 锁内 CAS（测试压力验证） | 跨主机需共识/事务 |
| 伪造凭据/回执/吊销列表 | 全部 Ed25519 签名，公钥带外登记；篡改即验签失败 | 生产用审计库 + 密钥管理/HSM |
| 柜端/核验服务想追踪学生 | 凭据不含身份；tag 每周随机独立；身份映射仅在 Issuer | Issuer 被攻破即全链接（题目信任发放处） |
| 旁观者拿到多周柜端/核验日志做关联 | 无跨周稳定标识（测试序列化视图断言） | 若未来用确定性假名需换盲签名/群签名 |
| 付款端被要求枚举借用名单 | 无 API、无导入依赖、回执 pull 提交 | 需制度+代码评审保证不新增查询接口（边界测试守门） |
| 回执重放/伪造退款 | receipt_id 单次表 + 柜公钥验签 + 支付令牌 + 押金状态 | 回执转移给他人的社交场景不在威胁模型 |
| 柜机崩溃/网络分区 | WAL+outbox+幂等+重启核账+三方审计 | 未模拟 Verifier/Issuer 自身崩溃恢复（均已落盘，可同法重启） |
| 旧周票跨周使用 | `week` 严格相等 | 如需“宽限一周归还”可把归还与开柜的周校验分离（本实现归还不校验周） |

### 可选演进：对发放处也不可链接（盲签发）

若要求连发放处都无法把出示的凭据关联到签发会话，可把 `Issuer.issue_credential`
改为 **RSA/ECDSA 盲签名**或基于通用密码库（`cryptography`）的盲签协议：学生
生成 `tag` 与盲化因子，发放处对盲消息签名且只记录 `(student_id, week, 签发计数)`
而不记录最终 tag；取消时则需要学生在取消流程中出示**吊销令牌**（如对 tag 的
可验证加密/成员累加器证明），或改用**按周的吊销累加器 + 零知识证明**。当前
实现选择题目明确赋予发放处身份知识的信任模型，以换取“发放处可精确同步吊销任意
未用票”这一要求的直接、可验证实现。

## 6. 运行产物的人工检查

跑完 `python3 run_demo.py` 后，打印的世界目录（`/tmp/anonlocker_demo_*`）保留
全部 JSON/JSONL 状态；可直接查看：

- `verifier/claims.json`：只有匿名 tag 与柜 id；
- `verifier/revocation.json`：累积吊销纪元与签名列表；
- `issuer/issuer_registry.json`：身份↔tag 映射（可信域）；
- `issuer/anon_ledger.json` + `events.jsonl`：tag 维度借还台账；
- `lockers/locker-a|b/wal.jsonl`：柜端签名事件链；
- `payment/payment_ledger.json`：押金流水与已提交回执去重表。

删除这些临时目录不影响仓库；测试使用独立 `TemporaryDirectory`。
