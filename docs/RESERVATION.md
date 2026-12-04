# 预约备货服务（Reservation & Stock-Prepositioning）协议与用法

本文档描述在既有「社区学校匿名借用小乐器」模拟系统（匿名周凭据、双柜、
Verifier 防双领、WAL 核账、押金退款、互换）之上新增的**预约备货**能力：
学校录入两柜在库实物与本周定时车次；学生凭仍可领用的本周匿名凭据约定
柜、品类与尚未开始的领用时隙下单；后端为全部新旧有效预约求可行的
「实物编号 + 车次路由 + 车位」备货安排，缺乐器的柜靠两柜间定时运输提前
备货；学生在约定时隙到约定柜凭原凭据实际领到所约乐器。

- 后端实现：[`anonlocker/reservation.py`](../anonlocker/reservation.py)
  （`ReservationService` + 纯函数 `solve_arrangement` / `enumerate_item_routes`）
- 柜机领用/现场门：[`anonlocker/locker.py`](../anonlocker/locker.py)
  （`Locker.reserved_pickup`、`Locker.borrow(category=...)` 备货门、归还入库钩子）
- 发放处取消钩子：[`anonlocker/issuer.py`](../anonlocker/issuer.py)
  （`cancel_student` → `ReservationService.on_credential_revoked`）
- 学生钱包：[`anonlocker/student.py`](../anonlocker/student.py)
  （`reserve_instrument / cancel_reservation / my_reservations /
  pickup_reserved_at / walkin_borrow_at`）
- 信任边界巡检：[`anonlocker/boundary.py`](../anonlocker/boundary.py)（第 7 项 +
  `reservation_source_isolated`）
- 端到端叙事演示：[`run_reservation_demo.py`](../run_reservation_demo.py)（80 项检查）
- 可复跑用例：[`tests/test_reservation.py`](../tests/test_reservation.py)（59 个用例）

运行：

```bash
python3 run_reservation_demo.py     # 中文分章端到端演示，退出码 0 = 80 项不变量成立
python3 run_tests.py                # 原 72 + 预约 59 = 131 个 unittest 用例
python3 -m unittest tests.test_reservation -v
python3 -I run_tests.py             # 隔离模式同样全绿（零第三方依赖）
make reservation-demo                # 等价于 python3 run_reservation_demo.py
```

---

## 1. 角色与信任边界（与原系统一致）

| 角色 | 在预约备货中的职责 | 可见字段 |
|---|---|---|
| 校方运营（可信侧） | 录入在库实物编号/品类/柜位与本周车次；推进时隙；发车确认整份清单；收货；取消班次；补登 ETA；查看柜员看板与全量快照 | 全部 `tag` 键控订单、实物、车次、装载/实收状态（可经发放处映射身份，仅其可信域） |
| 预约备货服务 `ReservationService` | 库存/车次/时隙、接单全局可行性、确定性备货规划、贪心保护、订单/车次状态机、幂等台账、重启核账 | 周凭据验签后的 `week/tag/cred_id`、实物编号、品类、柜号、时隙、车次/请求号；**不保存 student_id、押金、支付令牌** |
| 柜员（柜端） | 看待发车次当前装载清单与每班实收；发车确认；目标柜收货；执行模拟开柜/领用/归还 | 凭据/周/tag、预约号、规划实物编号、本柜 WAL/回执；柜端不接收学生身份 |
| 学生（持本人本周匿名凭据） | 下单、取消、查看**自己的**订单与无法兑现告知、按约到柜领用、取消后走现场领用、归还 | 本人凭据；本人订单投影（含本单规划实物/路由与通知）；看不到他人 tag/订单 |
| 付款端 `Payment` | 不变：仅凭本人支付令牌 + 柜端签名归还回执退款 | 与预约模块无 import/引用，无任何预约/借用枚举接口 |

预约服务只依赖 `protocol/codec/ed25519/idempotency/storage`（由
`boundary.reservation_source_isolated` 可执行巡检，禁止 import
issuer/locker/payment/world/student/boundary/exchange）。它用发放处**公钥**
验签周凭据；可选挂接 Verifier 仅用于吊销检查。

## 2. 装配与启用

`build_world` 总是装配独立目录 `reservation/`（自带 Ed25519 密钥与
`reservation_state.json`、签名 `events.jsonl`、`requests.json` 幂等台账），
并把服务挂钩到两个柜机与发放处取消路径；但只有显式启用的试点柜才走
预约领用/现场备货门/归还入库：

```python
from anonlocker.world import build_world
from anonlocker import protocol as p

world = build_world("/tmp/my_res_world")
res = world.enable_reservation([p.LOCKER_A, p.LOCKER_B])  # 试点两柜
# 也可 res.set_library_enabled("locker-a", True/False)
```

未启用时 `Locker.borrow/return_item` 与旧行为逐字一致（原 72 个用例与
两个既有演示不受影响，`tests/test_reservation.py` 中
`test_legacy_borrow_unchanged_when_reservation_disabled` 固定该行为）。

重启（模拟服务进程/柜机重启，全部事实从磁盘重建）：

```python
res2 = world.restart_reservation()   # 新实例；issuer 与所有柜的挂钩自动改指它，
                                     # 并按柜端 WAL 收敛准备中/已开柜的窗口
locker_b = world.restart_locker(p.LOCKER_B)  # 柜机重启；自动重挂 exchange/reservation
```

## 3. 后端调用入口（HTTP 同构的 `call` 分派）

`ReservationService.call(request: dict) -> dict` 是统一后端入口，请求为普通
JSON 友好字典（与签名信封报文同构，替换传输层即可成为 HTTPS+JSON 服务）。
所有写操作带客户端选择的 `request_id`：同一 `request_id` + 同一 op + 同一
规范化内容，重送返回**首次办理的原结果**（响应带 `"replayed": true`）；
同号改内容/换 op 返回 `REQUEST_ID_CONFLICT`。台账持久化在
`reservation/requests.json`，重启后仍生效。

| `op` | 关键入参 | 说明 |
|---|---|---|
| `register_inventory` | `items=[{instrument_id, category, locker_id}]` | 校方录入两柜**在库**实物；同编号同品类重复登记幂等；改品类 → `INVENTORY_CATEGORY_CONFLICT`；柜号非法 → `UNKNOWN_LOCKER` |
| `register_trip` / `register_trips` | `trip` 或 `trips=[{trip_id?, origin, destination, depart_slot, arrive_slot, capacity}]` | 录入本周车次；起讫柜必须是 A/B 且不同；`0 ≤ depart < arrive`；`capacity ≥ 1`（件，品类共用）；可自带 `trip_id`（重复 → `TRIP_EXISTS`）；批次任一非法整体不生效 |
| `advance_slots` | `slots=n`（或 `set_current_slot` 的 `slot`） | 推进统一时隙钟；过期订单释放、过出发时隙未发的车次置 `MISSED` 并触发保护重排 |
| `create_reservation` | `credential`（密封周凭据）, `locker_id`, `category`, `slot`, `request_id` | 下单；**仅当全部新旧有效预约存在共同可行备货安排时接单**，否则 `ORDER_PLAN_INFEASIBLE` 且不建单、不动旧安排 |
| `cancel_reservation` | `credential`, `order_id?`, `request_id` | 学生取消本人当前/指定订单；触发重新备货 |
| `my_view` / `get_order` | `credential`（+`order_id`） | 本人全部订单的私有投影；非本人订单 → `NOT_ORDER_OWNER`（不泄露存在性） |
| `board` | — | 柜员/校方看板：时隙、各柜分品类库存、每车次当前装载清单/状态/实收/overdue/ETA 历史、活跃订单 |
| `admin_snapshot` | — | 校方可信侧完整 tag 键控状态 |
| `depart_trip` | `trip_id`, `request_id` | 发车：确认**整份当前装载清单**为固定 manifest，校验在库于起始柜与车位；实物即刻 `IN_TRANSIT` 离开起始柜；同一班仅一次 |
| `receive_trip` | `trip_id`, `received_item_ids?`, `request_id` | 目标柜确认收下整班来件（默认即 manifest；显式清单须与 manifest 同集，否则 `TRIP_RECEIPT_MISMATCH`）；实物入目标柜 `IN_STOCK`；同一班仅一次 |
| `update_trip_eta` | `trip_id`, `arrive_slot`, `request_id` | 仅对已发车未收班次；新时隙必须晚于当前计划；触发保护重排 |
| `cancel_trip` | `trip_id`, `request_id` | 仅出发前 `SCHEDULED` 可取消；未离柜的装载件留在起始柜；触发保护重排 |
| `set_library_enabled` | `locker_id`, `enabled` | 开关某试点柜的预约门 |
| `rollover_week` | `week?`, `request_id` | 换周：旧周活跃预约/车次失效，时隙格归零 |

实物领取**不在** `call` 内，而在柜机端点（与既有 `Locker.borrow` 同构）：

```python
locker.reserved_pickup(credential, order_id, verifier, issuer, request_id=...)
```

它依次执行：本地验签/周校验 → `ReservationService.prepare_pickup`
（归属、约定时隙窗口、规划实物**已实际收到本柜在库**，并把实物置
`PICKUP_HELD`、订单置 prepared）→ Verifier `claim`（周 tag 原子 CAS，
沿用防双领）→ 以**规划的具体实物编号**占用柜槽并追加签名 `BORROW` WAL
（事件带 `reservation_id`，已加入字段白名单）→ outbox 核账送达发放处 →
`complete_pickup`（订单 `FULFILLED`、实物 `OUT`）。带 `request_id` 的整笔
领用由柜端 `pickup_requests.json` 幂等台账保护；WAL 中已存在该预约
BORROW 时的重试走 WAL 恢复分支，不再 claim/开第二次柜。

学生钱包封装（自动带本人最新周凭据）：

```python
stu = Student("alice", world)
stu.pay_deposit(100)
cred = stu.fetch_weekly_credential()["credential"]

world.reservation.register_inventory([...], request_id="inv-1")
world.reservation.register_trips([...], request_id="trips-1")

r = stu.reserve_instrument(p.LOCKER_B, "violin", slot=3,
                            request_id="book-alice", credential=cred)
order_id = r["order"]["order_id"]
# ... 校方发车/收货、推进时隙到 3 ...
pk = stu.pickup_reserved_at(world.lockers[p.LOCKER_B], order_id,
                            request_id="pick-alice", credential=cred)
assert pk["instrument_id"] == r["preparation"]["assigned_item_id"]
```

完整叙事见 `run_reservation_demo.py`（80 项检查，分 7 章、每章独立世界）。

## 4. 时隙（slot）网格与排程规则

预约服务维护独立的整数时隙钟 `current_slot`（持久化在状态文件），与模拟周时钟
`Clock`（用于签名时间戳/周号）配合。约定：

- 时隙 `s` 相对当前钟 `c`：`s > c` 尚未开始（下单只接受 `slot > current_slot`，
  否则 `SLOT_NOT_FUTURE`）；`s == c` 为该时隙进行中（按约领用窗口）；
  `s < c` 已过去。
- 领用窗口：`prepare_pickup` 要求 `current_slot == order.slot`（早于 →
  `PICKUP_TOO_EARLY`；晚于且尚未扫到 → 就地置 `EXPIRED` 并返回
  `ORDER_EXPIRED`）。`advance_slots/set_current_slot` 的扫描会把所有
  `slot < current` 的活跃订单置 `EXPIRED` 并释放其分配。
- 车次有 `depart_slot < arrive_slot`。排程允许**同一时隙**衔接：
  `前一段到达时隙 ≤ 下一段出发时隙`（等号可用），计划到达时隙与领用时隙
  相等也可排程；但**实际操作仍须先收货**——`receive_trip` 完成后实物才是
  目标柜 `IN_STOCK`，`prepare_pickup` 与下一班 `depart_trip` 的在柜校验
  都只认真实状态。
- 到点未发：扫描/发车校验发现 `current > depart_slot` 的 `SCHEDULED` 车次
  置 `MISSED`，此后不能再发（`TRIP_DEPARTURE_WINDOW_PASSED` /
  `TRIP_NOT_SCHEDULED`）。`current == depart_slot` 当槽仍可确认发车。
- 逾期来件：`DEPARTED` 车次在 `current > arrive_slot` 且未收货时为 overdue；
  其 manifest 实物在规划器中**整体不可用**（不计入备货），直到
  `update_trip_eta` 登记更晚到达时隙（规划器按新到达重新可用）或
  `receive_trip` 实际收下。柜员看板的 `overdue` 字段实时计算。

## 5. 库存与车次状态机

实物（以编号为键）状态：

```
IN_STOCK ──depart(所在车次装载)──▶ IN_TRANSIT ──receive(到目标柜)──▶ IN_STOCK(目标柜)
   │                                │
   │ prepare_pickup（预约领用）      │ 逾期且无新 ETA：规划器排除（状态不变）
   ▼                                ▼
PICKUP_HELD ──claim+WAL+complete──▶ OUT（学生持有，不计入备货）
   └─claim 失败 abort──────────────▶ IN_STOCK（原柜）
WALKIN_HELD（现场门选中）─complete─▶ OUT；claim 失败 release ─▶ IN_STOCK
OUT ──Locker.return_item（含互换核对）──▶ IN_STOCK(收件柜，按实际来件编号 upsert)
```

- 学校录入的是「两柜**在库**实物」；学生手上未归还（`OUT`）的实物不进入
  资源集。归还钩子把**实际返回编号**写入收件柜库存；编号首次出现（例如互换
  后带回的、未在预约目录登记的实物）也会 upsert，品类可由校方之后
  `register_inventory` 补登（`category=None` 的记录允许升级，不报冲突）。
- 车次状态：`SCHEDULED → DEPARTED → RECEIVED`；`SCHEDULED` 可被校方
  `CANCELLED`，或过时隙变 `MISSED`。发车时把当时的 `planned_load`（规划器
  产出的可调清单）快照为不可变 `manifest`；此后装载不可改，已发出的乐器
  只能沿该车次继续走（规划器把 DEPARTED manifest 当作固定腿）。
- 容量：每个车次 `capacity` 是**件数**，所有品类共享；规划器对每条
  scheduled 腿做 `edge_load ≤ capacity` 约束；`depart_trip` 再次校验
  整份清单长度与每件实物确实 `IN_STOCK` 于起始柜（`TRIP_CAPACITY_EXCEEDED` /
  `TRIP_LOAD_INVALID`）。

## 6. 备货规划器（确定性、精确、可对拍）

`solve_arrangement(orders, items, trips, now)` 是纯函数（
`anonlocker/reservation.py`，与 exchange 的 DP 同样可独立单测）：

1. **路由枚举** `enumerate_item_routes`：
   - `IN_STOCK` 于柜 L：空路径（已在目标柜，到达时刻 `-1`）；并沿所有
     `SCHEDULED`、`depart_slot ≥ now`、时间衔接（前段到达 ≤ 本段出发，
     等号允许）的车次做简单路径 DFS，支持多腿中转（A→B→C 同样成立，
     试点两柜下通常是直达，但状态机与规划器通用）。
   - `IN_TRANSIT`（DEPARTED 车次）：固定首腿到该车 `destination`、到达为
     有效 `arrive_slot`（ETA 更新后的值）；若 `now > arrive`（逾期无新
     ETA/未收）→ 无路由；否则可在收货后再接 scheduled 腿。
   - `PICKUP_HELD/WALKIN_HELD/OUT`：不是资源。
2. **选项**：每个订单（`order_id, seq, locker_id, category, slot`）取
   品类相同、目标柜相同、路由到达 `≤ slot` 的全部 `(item, route)`。
3. **精确回溯**：订单按接单序号 `seq` 升序处理；选项按
   `(腿数, 到达时隙, 实物编号字典序, 路由车次元组)` 排序；DFS 维护
   已占实物（一件至多一单）与各 scheduled 车次已载件数（共享容量）。
   第一个完整解即**规范方案**，确定性可复现；失败即不存在共同可行安排。
4. 输出 `assignments={order_id: {item_id, route}}` 与
   `trip_loads={trip_id: [item_id,...]}`（按订单 seq 顺序累积）。

`tests/test_reservation.py::TestPlanner` 含 12 个用例，其中
`test_random_small_instances_match_brute_force_oracle` 用 120 组随机小实例
（随机库存状态、车次槽位/容量/状态、订单品类/时隙）与一个独立的
`itertools.product` 全枚举预言机逐案比对布尔可行性；另覆盖同槽等号、
共享车位、多腿衔接、紧衔接拒绝、逾期固定腿排除/ETA 恢复、规范选择等。

**接单规则**：`create_reservation` 先做全部输入校验，再以
`当前全部 ACTIVE 订单 + 新候选` 调用规划器；失败直接返回
`ORDER_PLAN_INFEASIBLE`，不分配 seq、不写订单、不替换既有 arrangement
（测试 `test_new_order_rejected_when_no_plan_for_all_orders` 固定
“拒新单不扰动旧单”）。成功后才持久化订单并 `_apply_arrangement_locked`：
写回每单 `assigned_item_id/route`，并用解的 `trip_loads` 重建所有
SCHEDULED 车次的 `planned_load`（发车前的调拨安排始终是最新规划）。

## 7. 扰动后的重新备货与接单顺序保护

以下变化在同一把服务锁内完成状态转移、持久化、签名事件，然后调用
`_reprotect_locked(reason)`：

| 触发 | 入口 | reason |
|---|---|---|
| 推进时隙导致车次过出发点未发 | `advance_slots/set_current_slot` 扫描 | `trip_missed` |
| 校方出发前取消班次 | `cancel_trip` | `trip_cancelled` |
| 已发车未收班次登记更晚到达 | `update_trip_eta` | `trip_eta_updated` |
| 学生取消 / 周凭据被取消（发放处钩子） | `cancel_reservation` / `on_credential_revoked` | `student_cancel` / `credential_cancelled` |

保护算法严格按题目“按接单先后依次保住仍能与已保住订单共同兑现的预约”：

```
kept = []
for order in ACTIVE orders sorted by seq:
    if solve(kept + [order]) 可行: kept.append(order); 记录该解
    else: order.status = UNFULFILLABLE; 写 notice（kind/reason/时隙/时间）;
          清空其分配; 追加 ORDER_UNFULFILLABLE 事件并纳入返回 unfulfillable
用最后一个成功解（恰覆盖最终 kept）应用安排、重建车次装载；
```

因此被保住的集合本身联合可行，且更早接单的订单优先于更晚订单
（`TestExpiryAndProtection.test_greedy_protection_keeps_earlier_orders...`：
B 柜本地货保早单、依赖误点车次的晚单被标记）。`UNFULFILLABLE` 是终态，
学生经 `my_view/get_order` 看到 `notice.kind=UNFULFILLABLE` 的告知
（模拟推送渠道缺失，以后端私有视图 + 签名事件作为“告知”落痕）。

普通**订单过期**（时隙越过）只释放该单，不做贪婪淘汰；若剩余订单的新
规划可行则重建可调装载，不可行（如恰遇逾期在途）则保留上一版已承诺
安排，等 ETA/收货等显式变化触发保护——避免一次纯时间推进把未来订单
误判无法兑现。

已发出的实物不受预约释放影响：误点/取消只针对未发车班次；DEPARTED 班次
的 manifest 继续运输，`receive_trip` 照常把来件收入目标柜
（“已发出的实物照常收货”）。

## 8. 领用、防双领与“失败不耗票”

- 预约领用入口是柜机 `Locker.reserved_pickup(...)`（带 `request_id` 时走
  `pickup_requests.json` 幂等台账）。**先** `prepare_pickup`（服务锁内
  校验凭据 tag 与订单归属、时隙、订单状态、分配实物的真实位置），
  只有物品已 `IN_STOCK` 于约定柜才把它置 `PICKUP_HELD`；若仍在途
  （含逾期）直接返回 `GOODS_NOT_ARRIVED`——此返回发生在 Verifier claim
  之前，测试断言 `Verifier.get_claim(tag) is None`，即周凭据未被用掉；
  收货后用**新请求号**重试即可成功（同一失败请求号重放仍返回原失败，
  与既有归还幂等语义一致）。
- 准备成功后才向 Verifier 提交 locker 签名的 claim：周 tag 的原子 CAS
  保证一张本周凭据至多一次真实开柜（与原系统同一机制）。claim 失败
  （DOUBLE_SPEND/REVOKED 等）调用 `abort_pickup` 释放 `PICKUP_HELD`。
- claim 赢后以规划的具体 `instrument_id` 分配柜槽（`_assign_specific_instrument`，
  找不到同编号槽则以该编号建槽），追加签名 `BORROW` WAL（新增白名单字段
  `reservation_id`），outbox 最佳努力送达发放处；随后
  `complete_pickup` 幂等地把订单置 `FULFILLED`、实物置 `OUT` 并记录
  `borrow_event_id/claim_id`。
- 崩溃窗口收敛：若 BORROW WAL 已落盘而完成/响应丢失，重试同一
  `request_id` 时柜端幂等台账返回原结果；即使台账记录缺失（进程在
  fn 完成与台账写之间被杀），`_reserved_pickup_once` 先扫本柜 WAL 中
  该 `reservation_id` 的 BORROW 事件，走恢复分支补做 `complete_pickup`，
  不再 claim/开柜。`World.restart_reservation()` 还会用所有柜的 WAL
  调 `reconcile_with_lockers`：恢复已开柜订单、释放无 BORROW 事实的
  陈旧 PICKUP_HELD、把 RETURN 事件的实际编号补入收件柜库存。
- 成功领用后 `cross_audit(world)` 仍一致（claim == WAL == 发放处台账）；
  测试 `test_happy_pickup_uses_claim_wal_and_audit`、
  `test_pickup_request_replay_opens_once`、
  `test_restart_both_services_then_replay_pickup` 固定这些性质。

## 9. 现场领用（取消后路径）与“取走后仍能兑现其他预约”

试点柜的普通 `Locker.borrow(cred, verifier, issuer, category=...)` 在
`reservation.is_library_enabled(locker_id)` 为真时进入备货门
`authorize_walkin(tag, locker_id, category)`：

1. 若该 tag 仍有 ACTIVE 预约 → `ORDER_ALREADY_ACTIVE`（提示先取消；
   题目规定路径是“取消后再走现场领用”），不 claim。
2. 枚举本柜 `IN_STOCK`、品类匹配（可空=任意）的实物，按编号字典序逐个
   尝试：把候选从资源中移除（模拟被取走），对**当前全部 ACTIVE 预约**
   跑 `solve_arrangement`；第一个仍使所有预约可行的候选即被原子置
   `WALKIN_HELD` 并**应用该余留规划**（其他预约可能被改配到别的实物/
   车次），随后柜机走既有 claim→开柜→BORROW（事件 instrument 为该具体
   编号）→ `complete_walkin`（OUT）；claim 失败释放 hold。
3. 没有在库实物 → `NO_AVAILABLE_INSTRUMENT`；任何候选取走都会破坏至少
   一个有效预约 → `WALKIN_RESERVATION_CONFLICT`（均在 claim 前返回，
   不耗周凭据）。

测试 `TestWalkInAndReturn` 覆盖：现场取货后预约自动改配并仍可按时领取、
无货拒领不 claim、单件货被预约占有时拒绝现场（取消后成功）、活跃预约
拦现场、未启用时旧流程不变。

## 10. 归还：按实际编号入收件柜，含互换后实物

`Locker.return_item` 在既有互换核对分支确定“本次实际收下的编号”后，
若该柜启用预约，调用 `ReservationService.accept_returned_item(
presented_or_accepted_item_id, locker_id, tag, return_event_id)`：
实物置 `IN_STOCK`、`location=收件柜`、清在途/持有标记，并以
`return_event_id` 幂等。事件与回执字段白名单不变（互换 era 的
`original_instrument_id/swap_deal_id` 继续保留）。

端到端联动测试 `test_return_after_exchange_swap_stocks_swapped_item`
（演示第 6 章同构）：两名学生先凭预约在 A/B 领到 `SW-X/SW-Y` → 经既有
互换 2 环撮合与末份确认换手（小安持 `SW-Y`）→ 小安在 A 柜按换到手的
实际编号 `SW-Y` 归还，互换核对通过、RETURN 事件带 `original_instrument_id=
SW-X`，预约库存把 `SW-Y` 记为 A 柜在库；签名回执仍经 Payment 单次使用
核验并退原押金。普通归还到异柜入库由
`test_return_stocks_actual_item_at_receiving_cabinet` 固定。

## 11. 并发、崩溃与“一套一致的业务顺序”

- 所有预约状态变更经 `ReservationService._lock`（可重入）串行；幂等台账
  自身有锁，锁序恒为「请求号台账锁 → 预约服务锁」；柜端领用/归还另有
  柜端请求号台账锁，归还路径为「柜端请求号锁 → 互换服务锁 →（事件后）
  预约服务锁」，领用路径为「柜端请求号锁 → 预约服务 prepare/complete →
  Verifier 锁 → 柜锁」，无反向获取，不会死锁。
- 每次状态转移先原子写 `reservation_state.json`（temp+fsync+rename），
  再追加 fsync 的签名 `events.jsonl`；`requests.json` 同样原子写。
  重启后 `ReservationService.restart` 从 `key.json` 恢复签名密钥并从
  状态/台账恢复全部事实。
- 重叠操作的可线性化顺序由各线性化点保证：
  - 下单 vs 下单：服务锁内“全局求解+提交”全序；并发测试
    `test_concurrent_bookings_never_exceed_shared_trip_capacity`
    （4 件货/车位 2/6 线程）断言恰好 2 单成功、4 单
    `ORDER_PLAN_INFEASIBLE`、装载不超车位、实物不重复。
  - 发车 vs 发车：`depart_trip` 的状态 CAS + 服务锁；8 线程并发同一班
    恰好一次成功、其余 `TRIP_ALREADY_DEPARTED`、`TRIP_DEPARTED` 事件
    恰好一条（`test_concurrent_depart_confirms_exactly_once`）。
  - 领用 vs 运输/收货/取消/过期：`prepare_pickup` 的实物状态检查是
    线性化点；先收货则可领、未收货则失败不耗票；取消/过期与领用按
    服务锁先后可解释为两种顺序（终态分别为 CANCELLED/EXPIRED 后领用
    被拒，或领用先完成则订单 FULFILLED）。
  - 归还 vs 备货调整：归还入库在 RETURN WAL 落盘后调用且按事件 id 幂等；
    互换 `accept_return` 仍是归还核对的线性化点（与既有互换测试的两种
    交错顺序一致）。
- 响应丢失重试：管理类 op 用同一 `request_id` 取回原响应；领用另有
  柜端幂等 + WAL 恢复；重启两个服务后重放同一领用请求仍只有一条 BORROW、
  一个 Verifier claim（`test_restart_both_services_then_replay_pickup`）。
- “待到件与有效预约不能丢失”：车次/订单/库存/台账全部持久化；重启
  恢复后 board/admin 快照完整，DEPARTED/RECEIVED/MISSED/CANCELLED 状态
  与 ETA 历史保留；`reconcile_with_lockers` 再与柜端 WAL 对账收敛。

## 12. 隐私与边界（诚实声明）

- 预约服务磁盘扫描测试断言 `reservation/` 全部文件不含
  `stu- / student_id / deposit / payment_token` 字节串；事件日志全部为
  本服务密钥签名的 `reservation_event`。
- 学生视图是逐人投影：`my_view/get_order` 只返回该凭据 `tag` 名下订单，
  投影不含 `tag` 字段本身；测试断言他人 tag/订单号不出现在本人视图 JSON；
  非参与人查询返回统一的 `NOT_ORDER_OWNER`/`UNKNOWN_ORDER`，不泄露存在性。
- 完整 tag 键控状态（含他人 tag、路由、通知）只出现在校方
  `board/admin_snapshot` 与运营响应中；`student_id↔tag` 映射仍只在发放处。
- 付款端源码隔离与无枚举接口的既有巡检不变；预约模块不导入付款/发放/柜端
  模块，也不向付款端提供任何名单。
- 与原项目一致：这是协议级单进程模拟（线程安全对象 + 原子 JSON/JSONL
  建模一致协调），不驱动真实硬件、不做跨主机共识；真实部署把
  `call` 字典换成 HTTPS+JSON、请求号表换成数据库唯一约束、时隙钟换成
  调度系统时间即可，状态机与规划/保护规则不变。

## 13. 可复跑用例地图（`tests/test_reservation.py`，59 例）

| 测试类 | 数量 | 覆盖 |
|---|---|---|
| `TestPlanner` | 12 | 空输入、本地优先、直达路由、到达晚于时隙拒绝、同槽等号、品类共享车位、多单容量/去重、3 节点中转与紧衔接、逾期固定腿排除/ETA 恢复、规范确定性、120 组随机对暴力预言机 |
| `TestSetupAndValidation` | 6 | 库存登记/重复幂等/品类冲突/非法柜号字段；车次规格校验/重复 id/批次原子；看板结构 |
| `TestBookingAdmission` | 7 | 下单即规划、一单/凭据、取消后可再约、未知品类/非未来时隙、伪造/跨周凭据、拒新单不扰旧单、请求号重放/冲突、私有投影与非属主拒绝 |
| `TestTripLifecycle` | 7 | 发车整单 manifest 与离柜状态、发车/收货各一次+重放、实收清单不符、过时窗 MISSED、超车位拒绝、ETA 校验/历史/收后不可改、出发前取消 |
| `TestExpiryAndProtection` | 5 | 时隙过期释放且不耗票、接单顺序贪心保护（早本地/晚误车）、全灭、取消班次保护、ETA 恢复 |
| `TestReservedPickup` | 7 |  happy path+claim/WAL/audit、重放恰好一次开柜与同号改内容冲突、过早、在途失败不耗票+收货后重试、错柜拒绝、已完成不可再备、双服务重启重放 |
| `TestWalkInAndReturn` | 7 | 现场门保预约并改配、无货拒领不 claim、破坏预约拒绝→取消后成功、活跃预约拦现场、归还按实际编号入异柜、互换后归还联动+退款、未启用旧流程 |
| `TestCancellationAndRevocation` | 3 | 学生取消释放并重排、发放处取消钩子释放+吊销、未知/他人订单 |
| `TestBoundaryAndDemo` | 3 | 活跃世界通过 `inspect_boundary`、预约存储无身份面+签名事件、子进程运行演示退出 0 且打印成功标记 |
| `TestReservationConcurrency` | 2 | 6 线程竞单不超共享车位恰 2 成、8 线程并发发车恰好一次 |

完整套件 `python3 run_tests.py` 共 131 例（原系统 72 + 预约 59），
`python3 -I run_tests.py` 隔离模式同样通过。
