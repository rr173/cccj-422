# 自定义信任边界与字段可见性说明

本模拟把系统拆成 **5 个互不共享内存、各自持有独立状态目录与密钥** 的角色。
本文档定义每条信任边界上**允许看到的字段**、密钥归属、数据流，以及哪些能力被
结构性禁止。仓库中的 `anonlocker/boundary.py` 会在每次演示/测试时扫描真实落盘
文件并校验这些边界（`inspect_boundary(world)`，29 个测试全绿）。

> 设计立场：题目明确规定“发放处知道学生身份和押金状态”，因此**发放处是显式
> 可信根**；匿名化的目标是让**柜端、核验服务、付款端**以及只拿到这些视图的
> 旁观者无法把周活动关联到真人、无法跨周追踪、无法从付款身份反查柜机。

## 1. 角色与密钥总览

| 角色 | 模块 | 状态目录（演示世界根目录下） | 持有密钥 | 信任锚 |
|---|---|---|---|---|
| 学生/钱包 | `student.py` | （内存；凭据由学生持有） | 本人支付令牌 `paytok-*`；持有凭据 C | 与发放处的学籍身份、与付款端的支付会话 |
| **付款端 Payment** | `payment.py` | `payment/payment_ledger.json` | 无签名私钥；登记柜 A/B 的 **Ed25519 公钥**（验回执） | 学校登记的柜端公钥（带外/目录分发） |
| **发放处 Issuer** | `issuer.py` | `issuer/issuer_registry.json`、`issuer/anon_ledger.json`、`issuer/events.jsonl` | 发放处 **Ed25519 签名私钥**（签凭据、吊销列表） | 学校学籍与押金台账（调用 Payment 点查） |
| **核验服务 Verifier** | `verifier.py` | `verifier/revocation.json`、`verifier/claims.json` | 核验服务 **Ed25519 签名私钥**（签 claim ack）；发放处公钥；柜 A/B 公钥 | 发放处公钥、柜端公钥注册表 |
| **取货柜 A** | `locker.py` | `lockers/locker-a/{key.json,wal.jsonl,outbox.json,cabinet.json,receipts.jsonl}` | 柜 A **Ed25519 私钥**（签请求/事件/回执）；发放处公钥、核验服务公钥 | 发放处/核验服务公钥 |
| **取货柜 B** | `locker.py` | `lockers/locker-b/...` | 柜 B 独立 Ed25519 私钥（与 A 不同）；同上公钥 | 同上 |

所有签名均为 Ed25519（RFC 8032，纯标准库实现，官方向量逐字节通过并与
OpenSSL 互验）。签名对象是“去掉 `sig` 字段后的规范化 JSON”（键排序、紧凑分隔、
UTF-8），因此同一条消息在任何语言/库下签名一致。

## 2. 各端可见字段清单（题目要求的核心表）

### 2.1 付款端（Payment）——只认钱与学生主动交来的回执

**它能看到：**

| 字段 | 来源 | 说明 |
|---|---|---|
| `student_id` | 学生支付会话 | 付款人真实身份（付款端本来就知道谁付了钱） |
| `payment_token` | `pay_deposit` 时发放 | 学生本人退款时出示的支付会话令牌 |
| `deposit_id` / `amount` / `state`(`HELD`/`REFUNDED`) / `paid_week` / `paid_at` / `refund` | 付款台账 | 押金流水 |
| 学生**主动提交**的归还回执中的：`receipt_id`、`locker_id`、`week`、`tag`、`event_id`、`instrument_id`、`ts`、`sig` | 柜端签名回执 | 仅在该学生来退款时才进入付款端；存入 `used_receipts` 做一次性去重 |

**它看不到 / 做不到：**

- ❌ 看不到任何借用名单、claim 表、柜端 WAL、发放处匿名台账；
- ❌ 代码中**没有** `list_borrows / all_tags / enumerate_*` 之类接口
  （`boundary.payment_has_no_enumeration_api` 自动检查公开方法名）；
- ❌ `payment.py` 的 AST 导入分析证明它**不导入** `issuer / locker / verifier /
  audit / world / student`（`payment_source_isolated`）；构造函数只接收状态目录与
  柜端公钥字典，运行时对象图中不持有任何业务组件引用；
- ❌ 不能按 `student_id` 反查借用/柜机——它连 tag↔学生映射都没有；
- ❌ 不能批量枚举“现有借用名单”：退款是 pull 模式，必须由学生拿着柜端回执逐个发起。

> 付款端在退款记录里会见到单个回执的 `tag`（匿名周代号），但这只是一张被提交的
> 凭证，不是可遍历的借用列表；它也无法用该 tag 向任何服务反查（没有对应 API）。

### 2.2 核验服务（Verifier）——在线协调，只见匿名凭证与柜身份

**它能看到（每条 claim 请求）：**

| 字段 | 位置 | 说明 |
|---|---|---|
| `credential.kind = "anon_credential"` | 凭据体 | 类型标识 |
| `credential.issuer = "issuer-main"` | 凭据体 | 签发者标识（用于选公钥验签） |
| `credential.cred_id` | 凭据体 | 单张凭据唯一 id（随机） |
| `credential.week` | 凭据体 | **是哪一周**（当前周校验） |
| `credential.tag` | 凭据体 | **本周防双领代号**（128 位随机，CAS 键） |
| `credential.sig` | 凭据信封 | 发放处 Ed25519 签名（Verifier 用发放处公钥验） |
| 请求信封 `locker_id` + 请求签名 `sig` | claim request | 发起柜的认证身份（A/B） |
| `ts / nonce` | 请求体 | 时间与防重放随机量 |
| 自身状态：`claims[tag] = {claim_id, tag, cred_id, week, locker_id, ts, status, revocation_epoch}` | `claims.json` | 谁赢了这次认领 |
| 最新吊销列表：`epoch`、累积 `revoked_tags[]`、签名列表 | `revocation.json` | 发放处同步发布 |

**它看不到 / 做不到：**

- ❌ 没有 `student_id`、姓名、押金、支付令牌等任何身份/金钱字段；
  `boundary` 扫描 `verifier/` 目录全部文件，断言不含 `stu-`、`student_id`、
  `payment_token`、`deposit` 字节串（`TestPrivacy.test_verifier_store_has_no_identity_surface`）；
- ❌ 没有任何以付款人身份为键的表或查询参数（`Verifier.claim` 签名里没有学生参数），
  因此题目所说“校验服务不能从付款人身份查到他在哪一柜”是**结构性不可能**，而非靠约定；
- ❌ 看不到发放处的 `student_id↔tag` 注册表，也看不到付款台账；
- 它**能**看到“某个匿名 tag 被哪个柜认领”，但 tag 与真人的映射只在发放处。

### 2.3 取货柜 A / B（Locker）——只看证明、周、代号与自己的事实日志

**它能看到：**

| 字段 | 来源 | 说明 |
|---|---|---|
| 凭据签名是否有效 | 本地用发放处公钥 `open_seal` | **证明有效**（验签 + 类型 + 当周） |
| `week` | 凭据体 | **是哪一周**；非本周直接 `WEEK_MISMATCH` |
| `tag` | 凭据体 | **本周防双领代号**；向 Verifier 认领的键、WAL/柜态/回执的关联键 |
| Verifier 裁决 | claim ack（Verifier 签名） | 成功则含 `claim_id`、`revocation_epoch`；失败原因 `DOUBLE_SPEND/REVOKED/...` |
| 自己产生的事件字段 | 自有 WAL | `event_id, type(BORROW/RETURN), locker_id, week, tag, ts, claim_id, cred_id, instrument_id, slot_id, borrow_locker, sig` |
| 自己的柜态 | `cabinet.json` | 槽位/乐器 id 与 `tag` 占用关系（模拟开柜） |
| 归还时按学生出示 tag **点查**到的匿名台账记录 | 发放处 `get_record(tag)` | 仅判断该 tag 是否 `BORROWED/RETURNED`，用于受理归还 |

**它看不到 / 做不到：**

- ❌ 收不到也不存储 `student_id`、姓名、押金状态、付款信息；
  `boundary` 用 `LOCKER_EVENT_ALLOWED_KEYS` / `RECEIPT_ALLOWED_KEYS` 白名单校验
  每个 WAL 事件与回执的键集合，并扫描 `cabinet.json` 无 `stu-/student_id/deposit/
  payment_token`；
- ❌ 不知道 `tag` 是怎么来的、与哪位学生对应；`tag` 由发放处为每张凭据独立随机
  生成，**不是** `H(student_id, week, key)` 之类的确定性派生，因此柜端即使保存
  多周日志，也无法把同一人的不同周活动对照起来（见 §4）；
- ❌ 看不到另一柜的 WAL（两柜状态目录独立）；跨柜协调只通过 Verifier 的 CAS 与
  发放处的匿名台账；
- ❌ 不能自行判定吊销：吊销裁决来自 Verifier（发放处签名列表的最新纪元）。

### 2.4 发放处（Issuer）——题目指定的身份可信根

**它能看到（且仅它完整持有）：**

- `issuer_registry.json`：`students[student_id]`（学籍身份、取消状态/纪元）与
  `issues[]`（`cred_id, student_id, week, tag, deposit_id, issued_at, state`）——
  即 **身份↔每周代号映射**；
- 通过 `Payment.deposit_status(student_id)` 点查押金状态（发放处知道押金状态）；
- 自己签名的凭据与累积吊销列表；
- `anon_ledger.json` / `events.jsonl`：柜端上送的、**仅以 tag 为键**的借还事实
  （BORROW/RETURN 事件、乐器/柜 id、状态 `BORROWED/RETURNED`）。

发放处内部把“身份注册表”和“匿名台账”分成两个存储对象/文件；它是唯一可以把
两者 join 起来的角色——这与题目赋予发放处的信任一致。发放处**不**把身份表下发
给 Verifier/柜端/付款端。

### 2.5 互换服务（Exchange，本次新增）——只认周凭据伪名与实物编号

详见 [`EXCHANGE.md`](EXCHANGE.md)。互换服务是学校运营的协调方，自带 Ed25519 密钥与
独立状态目录 `exchange/`（`exchange_state.json / requests.json / events.jsonl / key.json`）：

- **它能看到**：学生出示的本周匿名凭据经发放处公钥验签后的 `week/tag/cred_id`；
  校方目录 `instrument_id↔category`；意向（出价实物、愿换品类、登记序号）；
  环方案与成员的 `tag/实物编号/品类/确认状态`；请求号幂等记录（只存内容哈希与响应）。
  它**不持有 `student_id`、押金、支付令牌**，也不导入 Payment/Issuer 身份表；
  报名时通过 `Issuer.get_record(tag)` 只读匿名借还台账来核对“已领未还”事实。
- **学生端可见的是逐人投影**：`my_view/get_plan/confirm_plan` 的响应只含本人的
  `give/receive`（实物编号+品类）、环大小与确认进度；他人 `tag/intent_id`、
  凭据与签名不出现在投影中（有自动化断言）。完整环视图只出现在校方 `match/admin_snapshot`。
- **柜端归还边界不变并略有扩展**：仅对 `enable_exchange` 开启的柜，`Locker.return_item`
  把来件实物编号交给互换服务核对“当前应还实物”；RETURN 事件/回执在白名单内新增
  `original_instrument_id/swap_deal_id`，原始 BORROW 记录不动。柜端仍只看到 tag 与
  白名单字段；付款端仍只凭本人令牌+柜签名回执退款，与互换模块零 import。
- 可执行巡检 `inspect_boundary(world)` 新增两项：扫描 `exchange/` 全部文件不含
  `stu-/student_id/deposit/payment_token`；校验互换事件日志均为其密钥签名的
  `exchange_event`。`tests/test_exchange.py::TestExchangeBoundaryAndAudit` 与
  `run_exchange_demo.py` 第 8 节持续执行。

### 2.6 预约备货服务（Reservation，本次新增）——只认周凭据伪名、实物/车次/订单编号

详见 [`RESERVATION.md`](RESERVATION.md)。预约服务是学校运营的备货协调方，自带
Ed25519 密钥与独立状态目录 `reservation/`（`reservation_state.json / requests.json /
events.jsonl / key.json`），在世界装配时 Always 创建，但只有
`enable_reservation` 启用的试点柜才走预约领用/现场备货门/归还入库。

- **它能看到**：学生周凭据经发放处公钥验签后的 `week/tag/cred_id`（可选挂接
  Verifier 做吊销检查）；校方录入的 `instrument_id↔category↔柜位`；车次
  （起讫柜、时隙、共享车位、状态、装载/实收清单、ETA 历史）；订单
  （`order_id/seq/tag/目标柜/品类/时隙/状态/分配实物与路由/通知`）；请求号
  幂等记录。它**不持有 `student_id`、押金、支付令牌**；AST 隔离巡检
  `reservation_source_isolated` 证明其源码不导入 issuer/locker/payment/world/
  student/boundary/exchange。
- **学生端只有逐人投影**：`my_view/get_order` 按凭据 `tag` 过滤，投影不含
  `tag` 字段本身；非属主查询返回 `NOT_ORDER_OWNER/UNKNOWN_ORDER` 而不泄露订单
  存在性；测试断言他人 `tag/order_id` 不出现在本人视图 JSON。完整 tag 键控
  状态只在校方 `board/admin_snapshot`。
- **柜端边界延续**：预约领用仍由柜机用自己的密钥向 Verifier 抢同一个 tag CAS
  （防双领不变），BORROW WAL 仅在白名单内新增 `reservation_id`；柜端不接收
  学生身份，只看到 tag、预约号与规划实物编号。归还入库钩子只把**实际来件
  编号**（互换后即换入实物）写入预约库存，不改变付款边界——Payment 仍只凭
  本人令牌+柜签名回执退款，与预约模块零 import、零枚举面。
- 可执行巡检 `inspect_boundary(world)` 再新增三项：扫描 `reservation/` 全部
  文件不含 `stu-/student_id/deposit/payment_token`；预约事件日志均为本服务
  密钥签名的 `reservation_event`；预约源码模块隔离。
  `tests/test_reservation.py::TestBoundaryAndDemo` 与 `run_reservation_demo.py`
  第 7 章持续执行。

## 3. 数据流与边界穿越

```
学生(身份+支付令牌)
   │  ① 付押金 ──────────────► Payment（存 student_id↔deposit/token）
   │  ② 凭学籍身份申请周凭据
   ▼
Issuer ── deposit_status(sid) 点查 ──► Payment        （发放处被允许知道押金状态）
Issuer 生成随机 tag τ，用 Issuer 私钥签 C=(week,τ,cred_id,…)
   │  ③ 把 C 交给学生（原票）；Issuer 留存 sid↔τ
   ▼
学生持 C 到 柜 A 或 柜 B
   │  ④ 柜本地验 Issuer 签名、查 week
   │  ⑤ 柜用自己私钥签 claim_request(C) ──► Verifier
   │        Verifier：验柜签名→验 C 签名→查 week→查吊销纪元→tag CAS
   │  ⑥ Verifier 签 claim_ack（成功）或 DOUBLE_SPEND/REVOKED（失败）
   ▼
柜：WAL 落 BORROW 事件 → 模拟开柜 → outbox
   │  ⑦ 柜签名 locker_event ──(可能掉线/重启补送)──► Issuer 匿名台账（只含 τ）
   ▼
归还（可在另一柜）：柜按 τ 点查 Issuer 台账 → 受理 → WAL/RETURN → 签 ReturnReceipt
   │  ⑧ 学生本人 + 支付令牌 + 回执 ──► Payment
   │        Payment：用登记的柜公钥验回执签名 → receipt_id 去重 → 退该生 HELD 押金
   ▼
取消保证金（学生发起 → 发放处办理）：
   Issuer 把该生 tag 并入全局累积吊销集 → 签新 epoch RL
   │  ⑨ 同步发布 ──► Verifier 持久化（返回 durable ack）
   │  ⑩ 只有 ⑨ 成功后 Issuer 才向学生返回“取消成功”
   └─ 若有 BORROWED 未还 τ：押金留待回执退款；否则 Payment 取消即退
```

关键边界性质：

- 穿越到 Verifier 的消息里**没有** `student_id`；穿越到柜端的消息里**没有**
  `student_id/押金`；穿越到 Payment 的只有支付会话与学生主动提交的单张回执。
- ⑨ 是同步屏障：取消成功的语义就是“所有柜下次认领都会在 Verifier 看到新吊销
  纪元”，因为柜端开柜热路径永远实时调用 Verifier。

## 4. 跨周不可关联是如何成立的

1. 每个 `(学生, 周)` 的 `tag` 由 `secrets.token_hex(16)` 独立生成，与 `student_id`
   无任何函数关系，也不存在柜端/核验服务持有的“跨周派生密钥”；
2. 同一周内出示同一张凭据会得到同一个 `tag`（这是防双领所需）；跨周则是不同
   凭据、不同 `tag`、不同 `cred_id`；
3. 柜端日志、Verifier claims、吊销列表三者的记录键都是随机 `tag`，字段集合中没有
   可连接两周活动的稳定标识（测试把这些视图序列化后断言不含学生 id，并直接比较
   两周 tag/cred_id 不相等）；
4. 唯一能做跨周/身份关联的是发放处的身份注册表——它正是题目指定知道身份的一方，
   且该表从不离开发放处信任域。

## 5. 边界的自动化执行

- `anonlocker/boundary.py::inspect_boundary(world)` 输出 16 项检查，覆盖：
  Verifier 目录禁词扫描、两个柜 WAL/回执字段白名单与签名有效性、柜态文件禁词、
  Payment 枚举 API 缺失、Payment 源码导入隔离、发放处映射存在、Payment 台账内容、
  互换服务存储禁词与签名事件、预约备货服务存储禁词/签名事件/源码隔离；
- `tests/test_system.py::TestTrustBoundaryInspection` 在一个跑过并行借还、跨柜
  归还退款、两类取消的完整世界上要求全部检查通过；
- `tests/test_exchange.py` 与 `tests/test_reservation.py::TestBoundaryAndDemo`
  在含互换/预约活动的世界上再次要求 `inspect_boundary` 全绿；
- `run_demo.py` 第 7 节、`run_exchange_demo.py` 第 8 节、
  `run_reservation_demo.py` 第 7 章逐条打印这些检查。

## 6. 明确不在本边界模型内的事项

- 发放处自身被恶意管理员攻破或主动追踪：模拟中它是可信根（题目设定）；如需对
  发放处也不可链接，需引入盲签名/匿名凭据签发（见 `docs/PROTOCOL.md` §7 的演进
  方案），但那会改变“发放处可按学生精确吊销未用票”的实现方式。
- 回执是“学生持有的柜端签名证明”，模拟假设归还者即回执持有人；不防御学生间
  转移/合谋（题目明确退款凭“学生本人提供”的回执 + 支付会话）。
- 物理柜安全、乐器实物盘点、网络传输安全（TLS）不在模拟范围；协议报文本身已
  带签名，传输层可在部署时加 TLS 与柜端 mTLS。
