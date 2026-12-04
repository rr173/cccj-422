# 按实物编号召回（Recall by Item Id）协议与用法

本文档描述在既有「社区学校匿名借用小乐器」模拟系统（匿名周凭据、双柜、
Verifier 防双领、WAL 核账、押金退款、互换、预约备货）之上新增的**按实物
编号召回**能力：排练用乐器有时已借出或已装车，学校才发现故障；校方可按
**实物编号 + 原因**登记召回并查看案件进展；柜员始终知道每件召回物下一步
由谁处置（在柜→待检柜、在途→已发车次+目的柜、已发学生→待收回）；拿到
故障乐器的学生可凭**原借用凭据**查询召回与原因（即使本周已过或凭据对新
领用失效），并在任一试点柜办理**换发**（同品类、本柜实有可用、取走后仍
能兑现全部有效预约、编号字典序最小），或走原流程普通归还并只结算原借用
的一次退款。

- 后端实现：[`anonlocker/recall.py`](../anonlocker/recall.py)
  （`RecallService` + 派生去向解析 + 统一 `call` 入口 + 请求号幂等台账）
- 联动改动：[`anonlocker/reservation.py`](../anonlocker/reservation.py)
  （`RECALL_INSPECT` 状态、`recall_id` 标记、未发车清单移除与保护重排、
  收货/归还直达待检、`apply_recall_registration / complete_recall_repair /
  recall_replace_commit`）、[`anonlocker/exchange.py`](../anonlocker/exchange.py)
  （目录召回标记、待确认环级联失效、`apply_recall_marker /
  apply_recall_replacement / current_due_item / tag_history`、`RECALLED`
  意向终态、撮合过滤）、[`anonlocker/locker.py`](../anonlocker/locker.py)
  （`Locker.recall_replace` 柜端换发 + 签名 `RECALL_REPLACE` WAL + 柜端请求号
  幂等）、[`anonlocker/issuer.py`](../anonlocker/issuer.py)（接受
  `RECALL_REPLACE` 事件但不改借用状态）、[`anonlocker/student.py`](../anonlocker/student.py)
  （`recall_query / recall_replace_at / complete_recall_repair`）、
  [`anonlocker/world.py`](../anonlocker/world.py)（装配、`restart_recall`、
  挂钩重连）、[`anonlocker/boundary.py`](../anonlocker/boundary.py)（第 8 项
  巡检 + `recall_source_isolated`）、[`anonlocker/protocol.py`](../anonlocker/protocol.py)
  （召回原因码与 WAL 白名单字段）
- 端到端叙事演示：[`run_recall_demo.py`](../run_recall_demo.py)（5 章 83 项检查）
- 可复跑用例：[`tests/test_recall.py`](../tests/test_recall.py)（31 个用例）

运行：

```bash
python3 run_recall_demo.py     # 中文分章端到端演示，退出码 0 = 83 项不变量成立
python3 run_tests.py           # 原 131 + 召回 31 = 162 个 unittest 用例
python3 -m unittest tests.test_recall -v
python3 -I run_tests.py        # 隔离模式同样全绿（零第三方依赖）
make recall-demo               # 等价于 python3 run_recall_demo.py
make test-recall               # 只跑召回用例
```

---

## 1. 试点范围与角色边界

试点范围是**同时启用互换和预约的 A/B 两柜**，处理**已登记的实物**（在预约
库存 `reservation.items` 或互换目录 `exchange.catalog` 中登记、品类已知）。
`build_world` 总是装配独立目录 `recall/`（自带 Ed25519 密钥、
`recall_state.json`、签名 `events.jsonl`、`requests.json` 幂等台账），但
召回流程的完整语义在两柜都 `enable_reservation` + `enable_exchange` 的
试点世界中验证；既有未启用场景的行为保持不变（原 131 个用例全绿）。

| 角色 | 召回中的职责 | 可见字段 |
|---|---|---|
| 校方运营（可信侧） | 按编号+原因登记召回；查看案件与进展；实物接管到柜后用召回编号确认检修完成 | 全部 `recall_id/item_id/reason`、派生去向、匿名 `tag/week`、车次/柜号；可经发放处映射身份（仅其可信域） |
| 召回服务 `RecallService` | 案件生命周期、去向派生、登记联动编排、换发事务核心、学生私有投影、幂等/重启核账 | 验签后的凭据 `week/tag/cred_id`、实物编号/品类、召回号、柜号、车次、请求号；**不保存 student_id、押金、支付令牌** |
| 柜员（柜端） | 看每件召回物下一步处置；核对交回编号=当前应还且在召回；办理换发与普通归还；接管后确认检修 | 凭据/周/tag、召回号、实物编号、本柜 WAL/回执；柜端不接收学生身份 |
| 学生（持本人原凭据） | 查询自己手上是否有召回件及原因；交回故障件（普通归还或换发）；后续按新欠还编号归还 | 本人凭据；本人借用链与召回处置投影；看不到他人 tag/案件 |
| 付款端 `Payment` | **完全不变**：只凭学生本人支付令牌 + 柜端签名的原流程归还回执退款 | 与召回模块无 import/引用；无召回/借用枚举接口；换发不产生回执 |

召回服务只依赖 `protocol/codec/ed25519/idempotency/storage`（由
`boundary.recall_source_isolated` 可执行巡检，禁止 import
issuer/locker/exchange/reservation/payment/world/student/boundary/verifier/
network）。它用发放处**公钥**验签周凭据；对发放处/互换/预约/柜机全部通过
构造/装配注入的鸭类型引用调用，不在模块层导入，从而保持各后端的源码隔离与
独立状态目录边界。

## 2. 装配与重启

```python
from anonlocker.world import build_world
from anonlocker import protocol as p

world = build_world("/tmp/my_recall_world")
world.enable_reservation([p.LOCKER_A, p.LOCKER_B])   # 预约备货门/库存/车次
world.enable_exchange([p.LOCKER_A, p.LOCKER_B])      # 互换目录/归还核对
rc = world.recall                                     # RecallService
```

重启（模拟召回服务/柜机/其他后端进程重启，全部事实从磁盘重建）：

```python
rc2 = world.restart_recall()        # 重建 RecallService 并把 issuer/exchange/
                                    # reservation/两个柜的 recall 挂钩改指它，
                                    # 再按柜端 RECALL_REPLACE WAL 核账
res2 = world.restart_reservation()  # 新预约服务自动回挂 rc2
ex2  = world.restart_exchange()     # 新互换服务自动回挂 rc2
locker_b = world.restart_locker(p.LOCKER_B)  # 柜机重建，自动重挂三个后端
```

柜机的换发请求号台账在 `lockers/locker-x/recall_replace_requests.json`，
重启后同请求号重放仍返回原结果。

## 3. 后端调用入口（HTTP 同构的 `call` 分派）

所有入口都是普通 JSON 可序列化 dict；写操作接受客户端 `request_id`，
经 `IdempotencyStore` 做「同号同内容返回原结果、同号改内容拒绝
（`REQUEST_ID_CONFLICT`）」。

| op | 关键入参 | 说明 |
|---|---|---|
| `register_recall` | `item_id, reason, request_id` | 登记一案，立即生效；返回 `recall` 视图（含派生 `disposition`）、互换级联与预约重排摘要 |
| `complete_repair` | `recall_id, request_id` | 实物已实际接管到柜（预约项处于 `RECALL_INSPECT` 且标记匹配）后确认检修；恢复该件在接管柜为 `IN_STOCK`、清各处召回标记、案件 `CLOSED` |
| `replace_issue` | `credential, locker_id, presented_item_id, request_id` | 换发的服务端事务入口（幂等台账在召回服务）；柜端办理请用 `Locker.recall_replace`（额外写签名 WAL） |
| `student_query` | `credential` | 学生私有查询；**只验签发签名，不校验当前周、不查吊销** |
| `get_case` | `recall_id` | 校方/柜员单案进展视图 |
| `list_cases` | `status?`, `item_id?` | 案件列表（按登记 seq） |
| `board` | — | 柜员看板：全部案件 + 按下一步处置分组的召回号 + 计数 |
| `admin_snapshot` | — | 可信侧全量 tag/item/案件快照 |
| `reconcile` | — | 按柜端 WAL 汇总 `RECALL_REPLACE` 事实与开放案件 |

柜端换发（柜员在柜办理，推荐入口）：

```python
result = locker_b.recall_replace(
    credential=student_credential,      # 学生本人原周凭据信封（任意周）
    issuer=world.issuer,
    presented_item_id="F-R",          # 学生交回的故障实物编号
    request_id="replace-0001",        # 柜端幂等键
    recall_id="recall-...",           # 可选：与开放召回号交叉核对
)
```

学生钱包封装：`Student.recall_query(cred=None)`、
`Student.recall_replace_at(locker, item_id, request_id, credential=None)`、
`Student.complete_recall_repair(recall_id, request_id)`。

办理示例（完整可运行叙事见 `run_recall_demo.py` 第 4 章）：

```python
rr = world.recall.call({"op": "register_recall", "request_id": "rc-1",
                         "item_id": "F-R", "reason": "排练中琴身开裂"})
rcid = rr["recall_id"]
# 学生在 B 柜换发（原借用发生在 A 柜也可以，任一试点柜均可）
rep = student.recall_replace_at(world.lockers["locker-b"], "F-R",
                                 "replace-1", credential=old_cred)
assert rep["ok"] and rep["replacement_item_id"] == "F-N1"  # 字典序最小合格件
assert rep["receipt"] is None and rep["deposit_settled"] is False
# 之后持原凭据按当前欠还编号 F-N1 走原归还 + 本人回执退款（只退一次）
ret = world.lockers["locker-b"].return_item(
    old_cred, world.issuer, presented_item_id="F-N1", request_id="return-1")
payment.refund_for_return(student_id, token, ret["receipt"])
# 故障件 F-R 已在 B 柜待检；柜员凭召回号确认检修
world.recall.call({"op": "complete_repair", "request_id": "fix-1", "recall_id": rcid})
```

## 4. 案件状态机与「下一步由谁处置」的派生

每个召回案 `RecallCase` 保存：`recall_id`（服务端生成 `recall-<hex>`）、
`seq`、`item_id`、`category`、`reason`、登记时间/周、`status`
（`OPEN → CLOSED`）、登记瞬间的去向快照、被级联失效的互换环、预约保护
重排摘要、`replacements[]`（换发链）、`repair`（检修确认记录）、
`history[]`。

案件**不保存易被旧动作覆盖的「当前位置」可变字段**；`get_case/board` 的
`disposition` 由 `RecallService._disposition_locked` 按权威存储实时派生，
解析顺序刻意保证「已成交互换以实际换到手的实物为准」：

1. **互换持仓** `exchange.holdings` 中 `item_id == 召回件 且 status=HELD`
   → `STUDENT_RETURN`（带匿名 `tag/week`、`holder_origin`）。这覆盖了
   2/3 人环交割与召回换发后的真实持有人。
2. **预约库存项** `reservation.items[item]`：
   - `RECALL_INSPECT` 且有柜位 → `INSPECTION_CABINET`（待检柜）；
   - `IN_STOCK` 且有柜位 → `INSPECTION_CABINET`（登记即接管在柜件，
     该件立即被置为 `RECALL_INSPECT`）；
   - `IN_TRANSIT` 且车次 `DEPARTED` → `IN_TRANSIT`（`trip_id/origin/
     destination/depart/arrive`，文案含「已发车次…目的柜…收下后直接待检」）；
   - `OUT` 且有 `held_tag` → `STUDENT_RETURN`；
   - `PICKUP_HELD/WALKIN_HELD` 交接窗口：若柜端 WAL 已有该件 BORROW 事实
     则按已领（`STUDENT_RETURN`，附 event_id），否则按在柜接管。
3. **发放处匿名台账 / 柜端 WAL 兜底**：BORROW 台账 `BORROWED` → 学生待收回；
   RETURN 事件 → 收件柜待检；WAL 最后事实兜底（覆盖开柜已完成但事件未送达
   发放处的掉线窗口）。

视图映射：`INSPECTION_CABINET → phase=INSPECT_PENDING`、
`IN_TRANSIT → IN_TRANSIT`、`STUDENT_RETURN → AWAITING_RETURN`、
闭环 → `CLOSED`。柜员看板 `board()` 给出三类计数与分组召回号。

## 5. 召回生效后的联动规则（一个登记事务编排）

`register_recall` 在召回服务锁内分配召回号后，依次调用两个后端的**原子
锁定方法**（锁序固定为 recall → reservation / exchange / locker；这些
后端的锁定段内不回调召回服务，阻断死锁环）：

### 5.1 互换（`ExchangeService.apply_recall_marker`）

- 在 `catalog[item]` 盖 `recall_id/reason/recalled_at` 数据标记；
- 遍历所有 `PENDING` 环，凡任一成员的 `give_item_id` 或
  `receive_item_id` 等于召回件，就复用既有
  `_invalidate_plan_locked(reason="recall")` 置 `INVALID` 并把环内全部
  `PENDING` 意向释放回 `ACTIVE`（返回 `freed_intent_ids`）。**包含该件的
  待确认互换失效；其他参与人随后可按现有规则撤回/重报/重新撮合**（演示
  第 2 章小博与新伙伴再成交）。
- 新意向登记 `_create_intent_locked` 与撮合过滤 `_match_locked` 检查目录
  标记：召回件不能再报名、不能进入新环（撮合结果 `skipped` 原因
  `RECALL_ITEM_BLOCKED`）。
- 登记时正以该件为 offer 的 ACTIVE 意向不被改写历史；它在撮合中被跳过，
  并在普通归还时由 `accept_return` 置 `RETURNED`，或在换发时由
  `apply_recall_replacement` 置新终态 `RECALLED`。
- 检修闭环时 `clear_recall_marker` 仅清除与该召回号匹配的标记（更新的
  开放召回不会被旧检修误清）。

### 5.2 预约备货（`ReservationService.apply_recall_registration`）

- 给库存项盖 `recall_id` 标记；规划器 `solve_arrangement` 的选项循环跳过
  任何带 `recall_id` 的件——因此**已发车的在途召回件仍留在固定 manifest
  与车次上（收货要求不变），但不会再被规划给新预约**。
- 从所有 `SCHEDULED`（未发车）车次的 `planned_load` 中移除该件
  （`removed_from_trips`）；`DEPARTED` 车次的 `manifest` 原样保留。
- 若该件当前 `IN_STOCK` 于某柜，立即置 `RECALL_INSPECT`（在柜件登记即
  接管待检）。
- 随后调用既有 `_reprotect_locked("recall_item_recalled")`：ACTIVE 预约按
  `seq` 接单顺序贪心，能与已保住前缀共同兑现的改配新实物/新路由，其余置
  `UNFULFILLABLE` 并写 `notice` 与签名事件；学生在 `my_view/get_order`
  看到私有告知。这与车次取消/误点/ETA 扰动走同一套保护规则。
- 现场领用门 `authorize_walkin` 的候选只取 `state==IN_STOCK`，召回隔离件
  天然出局；其「移除候选后全部 ACTIVE 预约仍可行」的逐候选裁决不变。

### 5.3 收货与归还直达待检

- `receive_trip` 对 manifest 中带 `recall_id` 的实收件置
  `RECALL_INSPECT @ 目的柜` 并在结果中返回 `recall_quarantined`；
  实收清单仍必须与 manifest 完全一致（`TRIP_RECEIPT_MISMATCH` 规则不变）。
- `accept_returned_item`（原归还流程的入库钩子）对带标记的来件置
  `RECALL_INSPECT @ 收件柜`（无标记时仍为 `IN_STOCK`，旧行为逐字不变），
  并返回 `recall_quarantined`。

## 6. 接管闸门与检修闭环

只有当预约库存项满足 `state==RECALL_INSPECT 且 location∈{locker-a,
locker-b} 且 recall_id==本案` 时，`complete_repair(recall_id)` 才成功；
否则返回 `RECALL_NOT_TAKEN_OVER` 并附带当前派生去向（仍在学生手上/在途）。
成功时：

1. `ReservationService.complete_recall_repair` 原子置该件 `IN_STOCK @
   接管柜`、清 `recall_id` 与原因；
2. `ExchangeService.clear_recall_marker` 清目录标记；
3. 案件 `CLOSED`、写 `repair.restored_locker/confirmed_at`、从
   `item_open_case` 移除该件；
4. 签名 `RECALL_REPAIR_CONFIRMED` 事件。

此后该件在该柜恢复备货/现场/互换可用；**同一实物可再次登记召回**（新
`recall_id`，`item_open_case` 允许新案；测试覆盖连续两次召回-闭环）。对
已闭环案件再用新请求号确认 → `RECALL_CASE_CLOSED`（单调不回退）；同请求
号重放走幂等台账返回原结果。

## 7. 学生查询：原凭据跨周/吊销仍可用

`student_query(credential)` 只做 `open_seal(credential, issuer_public_hex)`
与 `kind=="anon_credential"` 校验：**不比较 `cred.week` 与时钟周，不查
Verifier 吊销列表**——与既有归还路径「归还只查发放处匿名台账、不查吊销」
的设计一致。查询按凭据内 `tag` 投影：

- 当前欠还编号按权威顺序解析：互换 HELD 持仓 → 发放处 `BORROWED` 台账原
  领取件 → 预约 `held_tag==tag` 的 OUT/交接持有件 → 柜端 WAL 中该 tag 未
  被后续 RETURN 抵消的最后 BORROW（覆盖掉线未送达开柜）；
- 可见召回案的关联条件（满足其一）：召回件==当前欠还；本案有该 tag 的换发
  记录；派生去向的持有 tag==本 tag；该 tag 的原归还事件交回的正是本案件；
- 每个召回投影含 `in_hand`、`my_action`（`AWAITING_RETURN / REPLACED /
  RETURNED_TO_INSPECTION / IN_TRANSIT / REPAIRED_CLOSED / OTHER`）与中文
  处置说明、派生 `disposition`、换发记录；`borrowing.history` 汇总原领取
  BORROW、已成交互换 `SWAP_SETTLED`（含 deal_id 与给/收编号）、召回换发、
  原归还；
- 响应只含该 tag 的数据；召回存储与响应均无 student_id（边界巡检与磁盘
  禁词扫描固定）。

跨周演示：第 1 周借出并召回后 `clock.advance_week()`，用旧凭据查询仍见
召回与原因；用旧凭据在柜归还成功并拿到回执退款。吊销演示：
`issuer.cancel_student` 后 tag 进入吊销纪元（对新 claim 无效），旧凭据
查询/归还仍成功，押金凭回执一次退还。

## 8. 柜上换发（替换实物）事务

入口 `Locker.recall_replace`（柜端请求号台账
`recall_replace_requests.json`，内容哈希含凭据信封/交回编号/可选召回号），
核心 `RecallService._replace_issue_locked` 在召回锁内完成：

1. 验签凭据（任意周）；取该 tag 的发放处台账，不存在 →
   `RECALL_BORROW_NOT_FOUND`；已 `RETURNED` → `ALREADY_RETURNED`
   （原借用已结清，不能换发）。
2. 解析当前应还编号（`ExchangeService.current_due_item`：互换持仓优先，
   否则台账原领取件）。交回编号必须等于它，否则
   `RECALL_ITEM_NOT_CURRENT_DUE`（响应回带 `expected_item_id`；互换后以
   实际换到手的编号为准）。
3. 该编号必须有 OPEN 召回案，否则 `RECALL_ITEM_NOT_RECALLED`。
4. `ReservationService.recall_replace_commit(category, locker_id, tag,
   recall_id, old_item_id)` 在**一个预约锁事务**内：
   - 候选 = 该柜 `IN_STOCK`、同品类、无 `recall_id`、且不等于故障件的实物，
     按编号字典序排序；
   - 对每个候选做「假设该件被取走（trial 置 OUT）后对全部 ACTIVE 预约
     求 `solve_arrangement`」；**第一个可行候选即选中**（因此多合格件时取
     编号字典序最小；裁决规则与现场领用门一致）；
   - 全部候选都不可行 → `RECALL_REPLACEMENT_CONFLICT`（附 candidates）；
     无候选 → `RECALL_REPLACEMENT_UNAVAILABLE`。两种失败都在任何写入前
     返回，**借用与实物状态维持原样**，学生可另行普通归还（演示第 4 章
     第二节与 `tests/test_recall.py::TestRecallReplacement` 覆盖）；
   - 成功时应用余留规划，新件置 `OUT/held_tag=tag`（hold 标记
     `via=recall_replacement`），故障件置 `RECALL_INSPECT @ 办理柜`。
5. `ExchangeService.apply_recall_replacement` 把该 tag 持仓的当前编号改为
   新件（`due_chain` 追加 `recall_replacement` 链；`original_item_id` 与
   历史 deal 不动），并把提供旧召回件的活意向置 `RECALLED` 终态（若仍在
   PENDING 环则先级联失效——正常情况下召回登记已失效过）。
6. 召回案追加 `replacements[]`（含候选列表、选中件、保住的预约、柜号、
   tag、时间）与 history，签名 `RECALL_REPLACEMENT` 事件。
7. 回到柜端：`_assign_specific_instrument(new_id, tag, claim_id=None,
   cred_id)` 标记模拟柜槽；写签名 `RECALL_REPLACE` WAL（白名单字段含
   `recall_id/recalled_item_id/request_id`，`instrument_id`=新件）并
   best-effort 投递发放处（Issuer 接受该事件类型、只追加
   `recall_replacements` 链、**不改匿名台账状态**）；返回体 `receipt=None、
   deposit_settled=False、no_new_qualification=True`。

换发后的关键不变量（均有测试）：

- **不新增借用资格、不调 Verifier claim**：原周 tag 的 CAS 早已在原领取时
  赢过；换发不是新周领用，重复换发/重放不会二次开柜或消耗凭据；
- **不结清押金、不出退款回执**：Payment 完全无参与，押金仍 HELD；
- 原借用（发放处 tag 台账记录）仍 `BORROWED`，`borrow_event`（原领取编号/
  柜/event_id）与已成交互换 plan/deal/transfer 历史全部保留；
- 学生随后持**原凭据**按当前欠还编号（换发后的新件，或互换链上的实际件）
  走 `Locker.return_item`：互换归还核对接受当前编号，RETURN 事件/回执带
  `instrument_id=当前件` 与 `original_instrument_id=最初领取件`（跨互换+
  换发链仍正确），Payment 凭本人令牌+单次回执只退原押金一次，回执重放
  `RECEIPT_REPLAY`；
- 故障件在办理柜待检，柜员用同一召回号检修闭环后该件在该柜恢复可用。

柜端换发的幂等/崩溃语义与既有 `return_item/reserved_pickup` 同构：
请求号台账持久化原结果；响应丢失重送同号同内容得原 `event_id`（结果带
`replayed=True`）；同号改内容 → `REQUEST_ID_CONFLICT`；若进程在 WAL 落盘
后、幂等记录写入前崩溃，重放时 `_recall_replace_once` 先按 WAL 中相同
`request_id` 的 `RECALL_REPLACE` 事件恢复，不再执行核心事务。

## 9. 重叠操作的一致顺序与崩溃论证

模拟是单进程线程安全实现，每个后端一把 `RLock` + 原子 JSON 写/WAL fsync，
顺序规则与既有互换/预约子系统一致：

- **线性化点**：召回登记以「召回服务锁内分配召回号 → 互换/预约各自锁内的
  标记+级联+重排」为生效序列；柜端换发以预约 `recall_replace_commit` 的
  单锁选择+双件状态迁移为物理交接点；普通归还是 `exchange.accept_return`
  （当前应还核对）→ 签名 RETURN WAL → 预约入库钩子（按标记直达待检）；
  车次收货以 `_receive_locked` 的整份 manifest 状态迁移为点；检修以
  `complete_recall_repair` 的标记匹配+恢复为点。
- **锁序**：召回锁 → 预约锁/互换锁/柜机锁（短临界区）；预约/互换的锁定段
  只读写自身状态与数据标记，不回调召回；柜端在领域调用返回后才写 WAL。
  并发测试固定 8 线程同号登记同一实物（恰 1 案）与 8 线程同凭据换发
  （恰 1 次 WAL 交割，其余因当前欠还已变被拒）。
- **召回 vs 开柜**：开柜的柜端事实先于（或独立于）发放处投递落 WAL/预约
  OUT；召回去向解析把预约 OUT 与 WAL BORROW 置于发放处台账之前，因此
  「柜端已完成但尚未送达发放处的开柜，重新核账后仍算已领」，召回不会把它
  翻回可领库存（`test_offline_open_before_recall_counts_as_issued...`）。
- **召回 vs 互换交割**：待确认环在召回登记的互换锁内被级联失效；若末份
  确认先拿互换锁完成交割，召回随后在同一 `apply_recall_marker` 中按新持仓
  解析——召回目标是物理编号，交割后该件的真实持有人由 holdings 决定，
  学生查询与归还均以实际到手件为准。
- **召回 vs 发车/收货**：未发车清单在召回时移除并重排；已发车 manifest
  冻结，召回只盖标记，收货时按标记直达待检；收货 mismatch 仍拒绝。
- **重启/响应丢失**：所有写操作的请求号台账与状态/WAL 均落盘；
  `World.restart_recall/restart_reservation/restart_exchange/restart_locker`
  重建实例并重挂钩；重放同号同内容返回原结果，同号异内容拒绝。
- **补报旧动作**：发放处按 `event_id` 去重且 BORROW/RETURN 状态机单调
  （RETURN 只在非 RETURNED 时迁移）；预约入库按 `return_event_id` 去重；
  召回去向是实时派生、检修闭环单调（`item_open_case` 移除、案件 CLOSED
  拒绝再修）。测试 `test_late_old_report_cannot_overwrite_repair_state`
  重投旧 RETURN 信封与重复入库钩子后，已修复件仍为 `IN_STOCK`。

## 10. 隐私与信任边界（诚实声明）

- 召回存储（`recall/` 全部文件）只含 `recall_id/item_id/category/reason/
  tag/cred_id/locker_id/trip_id/request_id/事件签名`；`boundary.inspect_boundary`
  第 8 项扫描 `stu- / student_id / deposit / payment_token` 禁词、校验事件
  全部为本服务密钥签名的 `recall_event`，并执行 `recall_source_isolated`
  源码隔离巡检；`tests/test_recall.py::TestOrderingCrashAndBoundary` 在完整
  活动世界上断言全部巡检通过。
- 学生查询是按凭据 tag 的私有投影，不提供按身份/编号枚举他人召回的接口；
  校方看板是可信运营侧视图（与互换 `admin_snapshot`、预约 `board` 同级），
  其中持有人仅为匿名 tag/周次；真实身份↔tag 映射仍只在发放处。
- 付款端源码与 API 未改动、仍无借用枚举面；换发路径不触碰 Payment，退款
  只可能由学生本人提交的原流程签名回执触发，且 `receipt_id` 单次使用。
- 本系统仍是**协议级单进程模拟**（线程锁 + 原子文件写建模一致性），未覆盖
  真实硬件、跨主机分布式事务、发放处被攻破等；生产化应替换为 HTTP 服务、
  数据库事务与审计日志，并把上述状态机作为服务端权威实现。

## 11. 可复跑用例地图（`tests/test_recall.py`，31 例）

| 测试类 | 覆盖 |
|---|---|
| `TestRecallRegistration`（4） | 入参校验/未知件/原因必填；请求号幂等重放与同号异内容冲突；开放案去重与检修后同件再召回；未知/已闭环案件的检修规则 |
| `TestDispositionAndBoard`（3） | 在柜→待检柜+隔离状态；在途→车次/目的柜且清单保留；已发→匿名 tag 待收回+看板计数+磁盘无身份 |
| `TestRecallEffects`（5） | 召回件退出现场门（字典序下一可用）；在途召回件移出规划并改路由存活预约；未发车清单移除+接单顺序保护（早单存活/晚单 UNFULFILLABLE 告知）；含件待确认互换失效+他人释放再成交；新意向被 `RECALL_ITEM_BLOCKED` |
| `TestTripReceiptAndRepair`（3） | 收货直达 B 柜待检→检修恢复→同件再召回；接管前检修拒绝+普通归还接管；收货 mismatch 规则保留 |
| `TestStudentQueryAndReturn`（3） | 私有查询/原因/伪造凭据；跨周旧凭据查询+归还+一次退款；吊销凭据查询+归还+退款；互换后以实际到手件为召回目标且回执保留原领/deal |
| `TestRecallReplacement`（7） | 主链路（字典序最小、保预约、WAL、无回执/押金不动、重放/冲突、后续按新件归还只退一次、历史保留、核账/边界）；错件/未召回/伪凭据；无合格件冲突保持原样后普通归还；无同品类库存；服务 `call` 换发入口幂等 |
| `TestOrderingCrashAndBoundary`（6） | 全服务+柜机重启重放；断链开柜核账仍算已领；旧动作补报不覆盖检修；8 线程并发登记恰 1 案；8 线程并发换发恰 1 交割；边界巡检+源码隔离+禁词；演示子进程退出码与成功标记 |

演示 `run_recall_demo.py` 分 5 章 83 项检查：三种去向看板 → 清单/预约/
互换级联与再报名 → 收货待检/检修/再召回与跨周 → 换发主链路与无合格件
分支 → 离线/重启/补报/并发/边界。`make recall-demo` 或
`python3 run_recall_demo.py` 可复跑。
