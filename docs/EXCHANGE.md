# 互换服务（Instrument Exchange）协议与用法

本文档描述在既有「社区学校匿名借用小乐器」模拟系统上新增的**互换入口**：
学生在排练中途把已领到的小乐器与他人二人对换或三人轮换，成交后按换到手的
实物走现有归还流程正常归还、凭本人回执退原押金。

- 后端实现：[`anonlocker/exchange.py`](../anonlocker/exchange.py)（`ExchangeService` + 纯函数 `find_best_cycle_solution`）
- 请求号幂等：[`anonlocker/idempotency.py`](../anonlocker/idempotency.py)
- 柜端归还集成：[`anonlocker/locker.py`](../anonlocker/locker.py)（`Locker.return_item(..., presented_item_id=, request_id=)`）
- 学生钱包入口：[`anonlocker/student.py`](../anonlocker/student.py)（`Student.register_exchange_intent / confirm_exchange_plan / return_exchanged_at …`）
- 端到端叙事演示：[`run_exchange_demo.py`](../run_exchange_demo.py)（80 项检查）
- 可复跑用例：[`tests/test_exchange.py`](../tests/test_exchange.py)（43 个用例）

运行：

```bash
python3 run_exchange_demo.py          # 中文端到端演示，退出码 0 = 全部不变量成立
python3 run_tests.py                  # 原 29 + 互换 43 = 72 个 unittest 用例
python3 -I run_tests.py               # 隔离模式同样全绿（零第三方依赖）
```

---

## 1. 角色与信任边界（与原系统一致）

| 角色 | 在互换中的职责 | 可见字段 |
|---|---|---|
| 校方运营（可信侧） | 登记实物编号↔品类目录；发起撮合；查看完整环 | 全部 tag 键控状态（可经发放处映射到身份，仅其可信域） |
| 互换服务 `ExchangeService` | 目录、意向、撮合、方案、确认、交割、失效级联、归还核对决策 | 周凭据验签后的 `week/tag/cred_id`、实物编号、品类、意向/方案/请求号；**不保存 student_id、押金、支付令牌** |
| 学生（持本人本周匿名凭据） | 报名、撤回、重报、查看/确认自己的方案、按实物归还 | 自己的凭据；方案投影中只有**自己的**交出/换入编号与品类、环大小、确认进度 |
| 柜端 `Locker`（开启互换的库） | 现有归还流程中核对来件实物编号、签归还回执 | 凭据/周/tag、互换服务的核对结论、自己的 WAL/回执 |
| 付款端 `Payment` | 不变：仅凭学生本人支付令牌 + 柜端签名回执退款 | 与互换模块无任何 import/引用，无枚举接口 |

互换全程**不产生新开柜**（不调用 `Locker.borrow`、不新增 Verifier claim、不写 BORROW 事件），
**不产生押金收退**；实物换手是互换服务内的状态转移（模拟交割），最终归还仍走原柜端流程。

## 2. 装配与开启

```python
from anonlocker.world import build_world
from anonlocker import protocol as p

world = build_world("/tmp/my_world")          # 已自动装配 ExchangeService（独立目录 exchange/）
ex = world.enable_exchange([p.LOCKER_A, p.LOCKER_B])   # 在 A/B 两个库开启互换归还核对
# 不传参数则默认开启 A、B；也可 ex.set_library_enabled("locker-a", True/False)
```

- 互换服务随 `build_world`  Always 装配（自带 Ed25519 密钥与 `exchange/` 状态目录），
  但**只有被 `enable_exchange` / `set_library_enabled` 开启的柜**才在归还时核实物编号；
  未开启时 `Locker.return_item` 与旧行为逐字一致（既有 29 个用例与 `run_demo.py` 不受影响）。
- 重启互换服务（模拟进程重启，从磁盘重建全部状态）：

```python
ex2 = world.restart_exchange()   # 新实例；所有柜的 exchange 挂钩自动改指向它
```

## 3. 后端入口（HTTP 同构的 `call` 分派）

`ExchangeService.call(request: dict) -> dict` 是统一后端入口，请求为普通 JSON 友好字典
（与现有签名信封报文同构，替换传输层即可成为 HTTP 服务）。所有写操作带客户端选择的
`request_id`：同一 `request_id` + 同一操作 + 同一规范化内容，重送返回**首次办理的原结果**
（响应带 `"replayed": true`）；同一请求号改内容（或换操作）返回
`{"ok": false, "reason": "REQUEST_ID_CONFLICT"}`。请求号台账持久化在
`exchange/requests.json`，重启后仍然生效。

| `op` | 关键入参 | 说明 |
|---|---|---|
| `register_catalog` | `items=[{instrument_id, category}]` | 校方登记可参与互换的实物编号与品类；同编号改品类 → `CATALOG_CONFLICT` |
| `register_intent` | `credential`（密封周凭据）, `want_categories=[...]`, `request_id` | 以当时手上实物报名；品类必须在目录词表内 |
| `withdraw_intent` | `credential`, `request_id` | 撤回本借用当前意向；若在待确认环中则级联失效该环 |
| `reregister_intent` | `credential`, `want_categories`, `request_id` | 旧意向置 `SUPERSEDED`；若在环中先失效环；再以新登记序号建意向 |
| `match` | `intent_ids=[...≤18]`, `request_id` | 一次撮合一组意向；过滤无效/已有待确认方案者；返回若干独立环方案 |
| `confirm_plan` | `credential`, `plan_id`, `request_id` | 参与人确认自己的环；最后一份确认同事务交割 |
| `rollover_week` | `week?`（默认时钟周）, `request_id` | 换周：失效所有旧周待确认环、旧意向置 `EXPIRED` |
| `my_view` | `credential` | 本人当前意向 + 本人参与的全部方案（含已成交）的私有投影 |
| `get_plan` | `credential`, `plan_id` | 单个方案的参与人投影；非参与人 → `NOT_A_PARTICIPANT` |
| `admin_snapshot` | — | 校方运营视图（完整 tag 键控状态） |
| `set_library_enabled` | `locker_id`, `enabled` | 开关某柜的互换归还核对 |

学生钱包封装（`Student` 方法）自动带上本人最新周凭据：

```python
alice = Student("stu-alice", world)
alice.pay_deposit(100)
cred = alice.fetch_weekly_credential()["credential"]
opened = alice.borrow_at(world.lockers[p.LOCKER_A], cred)   # 领到 inst-...-00
world.exchange.register_catalog(
    [{"instrument_id": opened["instrument_id"], "category": "violin"}],
    request_id="req-cat-1")

r = alice.register_exchange_intent(["flute"], request_id="req-alice-reg")
plan = world.exchange.match([r["intent"]["intent_id"], bob_intent_id],
                            request_id="req-match-1")["rings"][0]
alice.confirm_exchange_plan(plan["plan_id"], request_id="req-alice-confirm")
# …对方最后确认后环 SETTLED，alice 的持有物变为换入实物…
ret = alice.return_exchanged_at(world.lockers[p.LOCKER_B],
                                presented_item_id="inst-...-flute",
                                request_id="req-alice-return")
alice.refund_with_receipt(ret["receipt"])     # 原押金 ¥100 凭回执退还
```

## 4. 报名资格与“以当时手上实物报名”

登记意向时服务按以下顺序校验（全部在同一把服务锁内）：

1. 凭据为发放处 Ed25519 签名的 `anon_credential`，且 `week == 当前模拟周`
   （伪造/篡改 → `BAD_CREDENTIAL`；旧周票 → `WEEK_MISMATCH`）。
2. `want_categories` 非空且每个品类都在校方目录词表中（`UNKNOWN_CATEGORY`）。
3. 该 `tag` 没有 `ACTIVE/PENDING` 的现行意向（`INTENT_EXISTS`；每笔借用同时至多一份）。
4. 确定手上实物：
   - 已有互换持仓（成交后再次报名）→ 用当前持仓实物；
   - 否则查发放处匿名台账：必须存在 `BORROWED` 记录，取其原始 BORROW 事件的
     `instrument_id`；**柜端尚未上报的开柜在原流程 `reconcile/flush_outbox`
     核账送达发放处之前查不到记录 → `ITEM_NOT_BORROWED`；核账后即可报名**。
5. 该实物编号必须在校方目录且有品类（`ITEM_NOT_REGISTERED`）；
   同一实物不得被另一条活意向出价（`ITEM_ALREADY_OFFERED`）。

## 5. 撮合算法与确定性排序

把每份合格意向视为一个顶点：出价实物 `o_i=(id_i, cat_i)`，接受品类集合 `W_i`。
有向边 `i → j` 存在当且仅当 `cat_i ∈ W_j`（i 交出的实物能被 j 接受）。
闭环长度只允许 2 或 3：环 `(v0,…,v_{k-1})` 中 `v_r` 把自己的实物交给 `v_{r+1}`，
并收到前驱 `v_{r-1}` 的实物。三人环的两个方向是**不同的换入分配**，都作为候选。

在至多 18 个顶点上用位掩码 DP（`2^18` 个掩码）求互不重叠环集合的全局最优，
比较层级严格按题目：

1. **覆盖人数最大**（所选环成员数之和）；
2. 把入选意向按登记序号 `seq` 升序排成序列，取该序号元组**字典序最小**的方案
   （实现中用“登记秩”的固定宽度成员编码，秩的顺序与 `seq` 一致，即使序号有间隔；
   对等大集合，秩元组字典序与真实 `seq` 元组字典序同序）；
3. 仍并列时，按同一登记顺序比较各人**换入实物编号**序列，取字典序最小
   （实物编号先按字符串字典序映射为秩，装入每人固定的登记序数位槽，最小整数即字典序最小）。

DP 以“掩码最低位顶点”锚定转移（不用该顶点 / 用包含它的某个环），三级目标编码为
可加整数，每个转移 O(1)。`tests/test_exchange.py` 中 `TestMatchingOptimizer` 用
60 组随机图与一个独立的暴力集合装填预言机逐案比对 `(覆盖, 序号序列, 换入编号序列)`，
并覆盖 2 环、3 环双向、覆盖优先于早序列、序列优先、换入编号字典序等情形。

一次 `match` 的输入列表允许包含不合格/已有待确认方案的 id：它们进入响应的
`skipped`（带原因），其余才进入优化；批次长度 `0 → BATCH_EMPTY`，`>18 → BATCH_TOO_LARGE`。

输出的每个环是一个独立 `plan`（`plan_id`、`match_id`、成员的 give/receive 快照、
`status=PENDING`、每人 `confirmed=false`），并把对应意向置 `PENDING`、写入 `ring_id`。
同一 `match` 产生的多个环**分别待确认、可独立办成**。

## 6. 确认、交割与“最后一份确认即换手”

- 学生用本人凭据对 `plan_id` 调 `confirm_plan`；服务校验签名/周/成员归属
  （非参与人 `NOT_A_PARTICIPANT`，且不泄露方案是否存在）。
- 同一人重复确认（新请求号）→ `ALREADY_CONFIRMED`；同一请求号重放 → 原结果。
- 每次确认持久化并追加签名 `PLAN_CONFIRMED` 事件；确认数达到环人数时，
  **在同一把服务锁、同一次状态持久化内**执行 `_settle_plan_locked`：
  - 每个成员的 `holdings[tag].item_id` 原子改为其 `receive_item_id`（品类同步，
    `origin="swap"`，记录 `deal_id`，`original_item_id` 不动）；
  - 环内每条意向置 `DEALT`（消耗）；方案置 `SETTLED` 并写 `settlement.transfers`；
  - 追加一条 `PLAN_SETTLED`（含全部 transfer）事件。
- 在最后一份确认之前，所有 `holdings` 仍是原实物：此时归还核对的“当前应还实物”
  就是原始取货物。测试 `test_ordering_return_before_last_confirm_invalidates_plan`
  与 `test_ordering_last_confirm_before_return_requires_swapped_item` 分别固定了
  两种交错的可线性化顺序。

成交后同一 `tag` 可凭新持仓再次 `register_intent`（新登记序号、新意向）；
历史方案与成交结果永久保留，`get_plan/my_view` 仍返回该次 `SETTLED` 结果。

## 7. 失效级联与再撮合

以下任一事件使**相关的 PENDING 环**置 `INVALID`（记录 `invalid_reason`），
环内其余意向从 `PENDING` 释放回 `ACTIVE`（`ring_id=None`），旧确认全部作废、
不能带入新方案：

| 触发 | 入口 | reason | 对触发者意向的处理 |
|---|---|---|---|
| 任一参与人撤回 | `withdraw_intent` | `withdraw` | 触发者意向 → `WITHDRAWN` |
| 任一参与人重报 | `reregister_intent` | `reregister` | 旧意向 → `SUPERSEDED`，新意向 `ACTIVE`（新 seq） |
| 归还手上实物被柜端收件 | `Locker.return_item` → `ExchangeService.accept_return` | `returned` | 该 tag 现行意向 → `RETURNED`，持仓 → `RETURNED` |
| 本周结束 | `rollover_week`（时钟推进后调用） | `week_end` | 旧周 ACTIVE/PENDING 意向 → `EXPIRED` |

级联在同一锁内完成并持久化、追加 `PLAN_INVALIDATED` 事件；同一次撮合产生的
**其他环不受影响**，可继续确认成交（`test_cascade_in_one_ring_does_not_kill_other_rings`）。
被释放且仍合资格的意向可进入下一次 `match`；新环的确认进度从 0 开始。

## 8. 开启互换的柜端归还与退款链

`Locker.return_item(credential, issuer, presented_item_id=..., request_id=...)`
在 `exchange.is_library_enabled(locker_id)` 为真时进入互换核对分支：

1. 必须提供 `presented_item_id`（来件实物编号，模拟柜端扫码/核对），否则 `MISSING_ITEM_ID`。
2. 调 `ExchangeService.accept_return(tag, presented_item_id, locker_id)`：
   - 取该借用**当前应还实物**：已成交互换后的 `holdings[tag].item_id`，否则原始
     BORROW 事件的 `instrument_id`；
   - 编号不符 → `WRONG_RETURN_ITEM`（带 `expected_item_id/presented_item_id/original_item_id`），
     **不写 RETURN 事件、不签回执、不改变任何状态**；
   - 相符 → 原子标记持仓 RETURNED、级联失效含该 tag 的待确认环、关闭其现行意向，
     返回收件结论。这一步就是“归还 vs 确认/撤回/换周”重叠时的线性化点。
3. 柜端照旧追加签名 RETURN WAL 事件并经 outbox 核账送达发放处；事件 `instrument_id`
   记实际还回的当前实物，额外字段 `original_instrument_id`（原始取货编号）与
   `swap_deal_id`（若来自成交互换）保留在事件与回执中（已加入
   `LOCKER_EVENT_ALLOWED_KEYS / RECEIPT_ALLOWED_KEYS` 白名单）。
   原始 BORROW 事件与发放处 `borrow_event` 永不修改。
4. 柜端签 `return_receipt`；学生用**本人支付令牌 + 本人提交的回执**调
   `Payment.refund_for_return`，验柜签名、`receipt_id` 单次使用后退还原押金；
   互换不触碰 Payment，付款端无任何借用/互换枚举面。
5. 带 `request_id` 的归还走柜端 `return_requests.json` 幂等台账：重送同号同内容
   返回同一回执与同一 `return_event_id`（`replayed=true`），同号改内容 →
   `REQUEST_ID_CONFLICT`；因此不会再次收件。

未开启互换的柜（或未装配 exchange 的世界）走旧分支：不校验来件编号、回执字段与
旧版完全一致——既有操作原样保留。

## 9. 并发、崩溃与“一个先后顺序”

- 所有互换状态变更经 `ExchangeService._lock`（可重入）串行；幂等台账自身有锁，
  锁序恒为「请求号台账锁 → 互换服务锁」，归还路径为「柜端请求号锁 → 互换服务锁」，
  无反向获取，不会死锁。
- 每次状态转移先原子写 `exchange_state.json`（temp+fsync+rename），再追加 fsync 的
  签名 `events.jsonl`；`requests.json` 同样原子写。重启后 `ExchangeService.restart`
  从 `key.json` 恢复签名密钥、从状态文件与请求号台账恢复全部事实；重放同一请求号
  直接取回原响应，不会重复交割/收件（测试覆盖登记、撮合、末份确认、归还四类重放）。
- 重叠操作的可线性化顺序：
  - 互换内部操作（确认/撤回/重报/撮合/换周）按获取服务锁的顺序全序；
  - 归还以 `accept_return` 的核对+级联为线性化点：若末份确认先拿锁 → 环已 SETTLED、
    当前应还变为换入实物，还原物会被 `WRONG_RETURN_ITEM` 拒绝；若归还先拿锁 →
    环被 INVALID，随后的确认得到 `PLAN_INVALIDATED`。两种顺序都有固定用例。
- 并发压力用例 `test_eighteen_all_compatible_intents_match_then_concurrent_confirm`
  在 18 份全兼容意向（单批上限）上撮合后，18 个参与人线程并发确认，断言所有环恰好
  SETTLED 一次、持仓各移动一次、`PLAN_SETTLED` 事件数等于环数；另有
  `test_concurrent_matches_on_same_batch_exactly_one_wins` 与
  `test_concurrent_distinct_registrations_all_persist`。

## 10. 隐私

- 互换服务只持有周凭据验签后的伪名 `tag` 与实物/意向/方案编号；磁盘扫描测试
  （`TestExchangeBoundaryAndAudit.test_exchange_store_has_no_identity_surface`
  与演示第 8 节）断言 `exchange/` 全部文件不含 `stu-`、`student_id`、
  `payment_token`、`deposit` 字节串。
- 参与人查询/确认的响应是逐人投影：只有本人的 `give/receive` 编号与品类、环大小、
  自己的确认状态与总进度；测试断言他人 `tag`、他人 `intent_id`、`sig`、`stu-`
  均不出现在本人方案视图 JSON 中。
- 完整环（含 tag 与意向成员）只出现在 `match` 的运营后端响应与校方 `admin_snapshot`
  中；`ExchangeService` 不向学生端返回这些字段，也不接触学生真实身份
  （`student_id↔tag` 映射仍只在发放处）。

## 11. 可复跑用例地图（`tests/test_exchange.py`，43 例）

| 测试类 | 覆盖 |
|---|---|
| `TestMatchingOptimizer` (6) | 空/无边、2 环、3 环双向字典序、覆盖优先、登记序列优先、换入编号字典序、60 组随机图对暴力 oracle |
| `TestCatalogAndRegistration` (8) | 目录登记/冲突、未知品类、未登记实物、掉线开柜核账后可报名、一意一向/撤回/重登、请求号重放与冲突、重报替换、伪造凭据/跨周 |
| `TestMatchServiceRules` (3) | 批次 0/19 边界、待确认意向过滤与混合批次、单批 2+3 环互不重叠 |
| `TestPlansConfirmationSettlement` (4) | 2 环全流程+隐私投影、3 环轮换流向、同批环独立确认、成交后用换入物再报名并换回、旧结果可查 |
| `TestInvalidationCascade` (5) | 撤回级联、重报级联+旧确认不带入+新方案重确认、归还级联+退款、换周失效+旧意向过期、单环失效不影响其他环 |
| `TestExchangeReturnIntegration` (6) | 错件拒收无回执、缺编号拒收、换入物归还+原始记录保留+回执退款+防重放、归还请求号幂等/冲突/恰好一次 RETURN、未开启柜沿用旧流程、互换无开柜无押金动账 |
| `TestIdempotencyRestartAndOrdering` (5) | 撮合重放、重启后末份确认重放不双交割、请求号跨操作冲突、归还先于末确认、末确认先于归还两种线性化 |
| `TestExchangeConcurrency` (3) | 18 上限批撮合+18 线程并发确认恰好一次成交、同批双撮合恰好一赢、12 线程并发登记序号无重复 |
| `TestExchangeBoundaryAndAudit` (2) | 含互换活动的世界通过 `inspect_boundary` 与 `cross_audit`、互换存储无身份面 |
| `TestExchangeDemoScript` (1) | 子进程运行 `run_exchange_demo.py` 退出 0 且打印成功标记 |

## 12. 明确不在模拟范围内

与原项目一致：这是协议级单进程模拟（线程安全对象 + 原子 JSON/JSONL 持久化建模
一致协调服务），不驱动真实硬件、不做跨主机分布式共识；Ed25519 为内置 RFC 8032
实现（原测试已与 OpenSSL 互验）。真实部署时把 `ExchangeService.call` 的字典请求/
响应换成 HTTPS+JSON、请求号表换成数据库唯一约束即可，状态机与排序规则不变。
