# 社区学校匿名借用小乐器 —— 可运行协议模拟

一个**零第三方依赖**（Python 3.11 标准库；Ed25519 为内置 RFC 8032 实现，并与系统 OpenSSL 3 双向互验）的端到端模拟系统，完整实现题目要求的匿名凭据、每周一件、双柜并行防双领、同步吊销、掉线重启核账、归还回执退款与自定义信任边界。**只模拟开柜**，不驱动真实硬件。

在原有匿名借用服务之上，本仓库先后新增两层能力：

- **排练中途的乐器互换入口**（二人对换 / 三人轮换，详见 [`docs/EXCHANGE.md`](docs/EXCHANGE.md)）：校方登记实物编号与品类，学生凭本周匿名凭据以手上实物报名、列愿换品类；后端在 ≤18 份意向中按「覆盖人数最多 → 登记序列最早 → 换入实物编号字典序最小」求互不重叠的 2/3 闭环；各环分环节凭凭据确认，末份确认与模拟换手同事务办成；撤回/重报/归还/换周使待确认方案失效并可再撮合；成交后按换到手的实物在开启互换的柜端走现有归还核对与本人回执退款；全链路请求号幂等、重启可重放、同号改内容拒绝。互换不新开柜、不收退押金、不向参与人泄露他人凭据/代号/身份。
- **排练前的预约备货入口**（详见 [`docs/RESERVATION.md`](docs/RESERVATION.md)）：校方录入两柜在库实物编号/品类与本周车次（起讫柜、出发/计划到达时隙、共享车位）；学生凭仍可领用的本周凭据约定柜、品类与尚未开始的领用时隙，每张凭据同时仅一单；**只有能为全部新旧有效预约同时找到「实物编号+车次路由+车位」安排时才接新单**。规划器是确定性精确回溯（含时间扩展路由、同槽衔接、共享容量、已发车固定腿、逾期排除）；发车确认整份装载清单后实物离柜，目标柜单次收货后才能交付或转下一班；车次误点未发/出发前取消/已发车晚点改 ETA 均按新条件重备货，并按接单先后贪心保住可共同兑现的预约、其余标记无法兑现并告知；取消、凭据吊销、时隙过期释放预约但已发实物照常收货；约定时隙凭原周凭据走 Verifier 防双领与 WAL 核账领到指定实物，到件在途失败不耗周凭据；取消后可走现场领用且取走后其他预约仍可兑现；归还按实际编号入收件柜库存（含互换后实物）。全链路请求号幂等、服务/柜机重启可重放、待件与有效预约不丢，预约存储与学生视图继续遵守匿名边界。

## 快速运行

```bash
# 一键演示（中文叙事 + 50 项自动检查，约 2~5 秒，退出码 0 表示全部不变量成立）
python3 run_demo.py

# 互换功能端到端演示（80 项检查：2/3 环撮合与字典序裁决、分环确认即换手、
# 换入物归还与原押金退款、四类失效与再撮合、请求号幂等/重启、换周、边界巡检）
python3 run_exchange_demo.py

# ★ 预约备货端到端演示（80 项检查，分 7 章独立世界：全局可行才接单、
# 车次发车/单次收货、约定时隙凭原票领指定实物、在途失败不耗票、
# 取消/过期/吊销释放、扰动后接单顺序保护与无法兑现告知、现场领用保护、
# 含互换的实际编号归还、重启幂等、匿名边界）
python3 run_reservation_demo.py

# 完整测试套件（131 个 unittest 用例：原 29 个 + 互换 43 个 + 预约 59 个，
# 含 120 组规划器随机对暴力预言机、并发竞单/并发发车、重启重放、边界巡检、
# 两个演示子进程、RFC 向量、OpenSSL 互验）
python3 run_tests.py
# 或： python3 -m unittest discover -s tests -v
# 只跑预约用例： python3 -m unittest tests.test_reservation -v
# 隔离模式同样可跑（证明不依赖任何 site-packages）
python3 -I run_tests.py
```

演示与测试都在临时目录创建完整世界（各角色独立状态目录），结束后自动清理（测试）或打印目录（演示）。

## 目录结构

```
/workspace
├── run_demo.py              # 中文端到端叙事演示 + 50 项不变量检查（原借用流程）
├── run_exchange_demo.py     # 互换（二人/三人）端到端叙事演示 + 80 项检查
├── run_reservation_demo.py  # ★ 预约备货端到端叙事演示 + 80 项检查（7 章独立世界）
├── run_tests.py             # unittest 入口（discover tests/test_*.py，共 131 例）
├── requirements.txt         # 无第三方依赖说明
├── Makefile                 # make demo / exchange-demo / reservation-demo / test
├── README.md                # 本文件（含需求追溯矩阵）
├── docs/
│   ├── TRUST_BOUNDARY.md    # ★ 自定义信任边界：付款/核验/柜端/发放处 各见哪些字段
│   ├── PROTOCOL.md          # 协议、消息格式、状态机、并发/崩溃论证、威胁模型
│   ├── EXCHANGE.md          # 互换协议、后端入口/报文目录、撮合裁决、幂等与线性化、用法
│   └── RESERVATION.md       # ★ 预约备货协议：时隙/库存/车次状态机、精确规划器、
│                            #   接单准入、贪心保护、发车收货、领用/现场/归还、重启与测试地图
├── anonlocker/              # 模拟系统包
│   ├── ed25519.py          # RFC 8032 Ed25519（纯 stdlib，测试内嵌官方向量）
│   ├── codec.py             # 规范化 JSON + 签名信封 seal/open_seal
│   ├── storage.py           # 原子 JSON 写 + append-only JSONL/WAL
│   ├── idempotency.py       # ★ 请求号幂等台账：同号同内容返回原结果，同号改内容拒绝
│   ├── clock.py             # 可推进的模拟周时钟
│   ├── protocol.py          # 消息工厂、原因码、字段白名单（含互换/预约原因码、reservation_id）
│   ├── payment.py           # 付款端：押金台账、凭回执退款、防重放、无枚举接口
│   ├── issuer.py            # 发放处：身份/押金、每周签发、累积吊销、匿名借还台账；
│   │                        #   ★ 取消学生时经 reservation 钩子释放其预约
│   ├── verifier.py          # 在线校验服务：验签、吊销纪元、tag 原子 CAS 防双领
│   ├── locker.py            # 取货柜 A/B：WAL、模拟开柜、outbox、归还回执、重启核账；
│   │                        #   互换归还核对；★ reserved_pickup 预约领用（请求号幂等+WAL恢复）、
│   │                        #   borrow(category=) 现场备货门、归还按实际编号入预约库存
│   ├── exchange.py          # 互换后端：目录/意向/确定性 2-3 环撮合 DP/分环确认/
│   │                        #   末份确认即换手交割/四类失效级联/归还核对/换周/统一 call 入口
│   ├── reservation.py      # ★ 预约备货后端：库存/车次/时隙钟、solve_arrangement 精确规划
│   │                        #   （时间扩展路由+共享容量+回溯+随机 oracle 对拍）、接单全局准入、
│   │                        #   发车/收货/ETA/取消状态机、接单顺序贪心保护与告知、
│   │                        #   领用准备-完成-释放、现场门、归还入库、重启对账、统一 call 入口
│   ├── student.py           # 学生端钱包/流程编排（互换 + ★ 预约下单/取消/查询/按约领用/现场）
│   ├── network.py            # 模拟链路（可掉线/注入失败）
│   ├── audit.py             # 三方核账 cross_audit
│   ├── boundary.py          # 信任边界可执行巡检 inspect_boundary（含互换/预约存储面与源码隔离）
│   └── world.py             # 装配世界：独立密钥与独立状态目录（★ enable/restart_reservation）
└── tests/
    ├── test_system.py       # 原 29 个端到端/单元测试
    ├── test_exchange.py     # 互换 43 个测试（撮合预言机、并发、重启、交错顺序、边界）
    └── test_reservation.py  # ★ 预约 59 个测试（规划器 oracle、准入/保护/车次/领用/
                             #   现场/互换归还联动/取消吊销/重启幂等/并发/边界/演示子进程）
```

## 角色与核心思路（一句话版）

- **发放处 Issuer** 是学校信任根：知道 `student_id` 与押金状态，每周给已交押金且本周未领的学生签发一张含**全新 128 位随机周代号 `tag`** 的 Ed25519 凭据；`student_id↔tag` 映射只存在于发放处。
- **核验服务 Verifier** 只认识凭据里的 `cred_id / week / tag / Issuer 签名` 和请求柜 `locker_id`；对 `tag` 做原子 CAS（未 claim → 写入唯一 claim），并持有发放处**同步发布**的累积吊销列表。它**根本没有身份字段**，因此不可能从付款人身份查到柜。
- **取货柜 A/B** 各自有独立 Ed25519 密钥与磁盘 WAL：先本地验签，再向 Verifier 抢 claim；赢了才模拟开柜并把带签名的 BORROW 事件 fsync 到 WAL/outbox，随后尽力送发放处；掉线则重启后补送核账。柜端任何日志只含 `week/tag` 等白名单字段。
- **付款端 Payment** 独立台账：收押金（同一学生同时至多一笔 HELD，防多付）；退款只走“学生本人支付令牌 + 柜端签名归还回执 + receipt_id 单次使用”的拉模式，**没有任何借用名单/标签枚举接口**，源码也不导入发放处/核验/柜端模块。
- **取消**：发放处把该学生（乃至全局累积）的 tag 签入新吊销纪元，**等 Verifier 持久化成功后才向学生返回“取消成功”**；此后原票在任意柜都被 `REVOKED`。已开柜的 tag 不被删除——发放处匿名台账永久保留 `BORROWED（本周曾领/待归还）→ RETURNED` 事实，归还流程只查台账不查吊销。

## 需求 → 实现 → 测试 追溯矩阵

| 题目要求 | 实现位置 | 自动化验证 |
|---|---|---|
| 已交保证金学生每周限一件匿名凭据 | `issuer.py: Issuer.issue_credential`（押金 HELD + 周去重）；`protocol.py: credential_body` | `TestIssuanceRules.test_deposit_required_before_credential`、`test_one_credential_per_student_per_week` |
| 发放处知道身份与押金状态 | `issuer.py` 身份注册表 + `payment.Payment.deposit_status` | `TestTrustBoundaryInspection`（映射存在性巡检） |
| 柜端只见“证明有效/哪一周/防双领代号” | `locker.py: Locker.borrow` 本地验签；`protocol.LOCKER_EVENT_ALLOWED_KEYS`；`boundary.inspect_boundary` | `TestTrustBoundaryInspection.test_full_world_passes_boundary_checks`、`test_locker...`（在 `TestPrivacy`/边界巡检内） |
| 旧周凭据不能对照出同一人其他周活动 | 每周独立随机 `tag/cred_id`（`secrets.token_hex`），无身份派生 | `TestPrivacy.test_cross_week_tags_are_independent_and_unlinkable` |
| 取消后未开柜凭据立即失效 | `issuer.Issuer.cancel_student` → `verifier.publish_revocation_list` 同步持久化；`Verifier.claim` 吊销检查 | `TestRevocation.test_cancel_before_use_invalidates_ticket_at_both_lockers` |
| 两柜并行接受不同凭据 | 线程 + Verifier 锁内 CAS + 持久化 | `TestConcurrency.test_different_credentials_parallel_on_two_lockers_both_open`、`test_many_distinct_credentials_concurrent` |
| 同一凭据至多实际开柜一次 | `Verifier._claims[tag]` 原子 compare-and-set；赢 claim 后才开柜 | `TestConcurrency.test_same_credential_race_exactly_one_open`（12 轮双线程竞抢） |
| 开柜后到送消息前可能掉线 | `network.SimLink`；`Locker` WAL+outbox 最佳努力投递 | `TestCrashAndReconcile.test_offline_after_open_crash_restart_reconciles` |
| 核验服务不能从付款人身份查柜 | Verifier 无身份字段/API；状态目录扫描禁词 | `TestPrivacy.test_verifier_store_has_no_identity_surface`；边界巡检第 1 项 |
| 被撤但已开柜的凭据保留曾领/待归还匿名记录 | `Issuer._ledger` tag 维度状态机，吊销不删台账；归还不查吊销 | `TestRevocation.test_revoked_used_credential_keeps_anonymous_pending_record` |
| 取消明确成功后原票在任何柜无效 | 取消返回前 Verifier 已存新 epoch；A/B 双柜实测 | 同上 `test_cancel_before_use...`；演示第 5 节 |
| 两柜重启后可核账已领事实 | `Locker.restart`（磁盘重建）+ `Locker.reconcile` + `audit.cross_audit` | `TestCrashAndReconcile.test_both_lockers_restart_after_activity`、`test_outbox_replay_is_idempotent` |
| 归还后不多付保证金 | Payment 每生至多一笔 HELD；回执退款一次；重放拒绝；新周期可再付 | `TestPayment...test_receipt_refund_happy_path_and_replay`、`test_no_overcharge_and_new_cycle_after_refund`、`test_refund_requires_still_held_deposit` |
| 付款端凭学生本人回执退款、不能枚举借用名单 | `Payment.refund_for_return`；无 borrow/list API；源码隔离检查 | `TestPaymentBoundaryAndRefund.test_payment_has_no_borrow_enumeration_surface`、`test_forged_receipt_and_bad_token_rejected` |
| 允许选通用密码库 | 纯 stdlib Ed25519（RFC 8032 官方向量逐字节一致 + OpenSSL 互验）；信封格式可无缝换 `cryptography` | `TestEd25519Vectors.*`（含 `test_openssl_interop_both_directions`） |
| 自定义信任边界说明各端字段 | `docs/TRUST_BOUNDARY.md` + `boundary.py` 可执行巡检 | `TestTrustBoundaryInspection`；演示第 7 节 |
| 只模拟开柜 | 全仓无硬件调用；开柜为状态转移 + 日志，结果带 `simulation only` 标记 | 演示/测试全部通过即证明 |

## 互换功能（本次新增）：需求 → 实现 → 测试 追溯矩阵

完整协议/报文/算法说明见 [`docs/EXCHANGE.md`](docs/EXCHANGE.md)；后端统一入口为
`ExchangeService.call({"op": ..., "request_id": ...})`（`anonlocker/exchange.py`）。

| 互换题目要求 | 实现位置 | 自动化验证 |
|---|---|---|
| 校方登记可参与互换的实物编号和品类 | `ExchangeService.register_catalog` / `catalog.json` 状态；`protocol` 原因码 `CATALOG_CONFLICT` | `TestCatalogAndRegistration.test_catalog_registration_and_category_conflict`；演示第 1 节 |
| 学生凭本周匿名凭据提交意向、列愿换品类，以当时手上实物报名 | `ExchangeService.register_intent`（验发放处签名+周）；持仓取自互换结算或发放处匿名台账 | `test_two_cycle_...`、`test_register_unknown_category_rejected`、`test_forged_and_cross_week_credentials_rejected` |
| 只有实际领到、尚未归还的登记乐器可参加；未上报开柜核账后即可报名 | `_create_intent_locked` 查 `Issuer.get_record`（`BORROWED`）+ 目录；掉线开柜用 `Locker.reconcile` 补送 | `test_offline_open_becomes_usable_after_reconciliation`、`test_unregistered_borrowed_item_cannot_register` |
| 每笔借用同时只能有一份意向；可撤回/重新登记 | `tag_intent` 指针 + `INTENT_EXISTS`；`withdraw_intent` / `reregister_intent`（旧意向 `WITHDRAWN/SUPERSEDED`） | `test_one_live_intent_per_borrow_then_withdraw_and_reregister`、`test_reregister_replaces_intent_and_keeps_one_current` |
| 一次撮合输入至多 18 份意向 | `_match_locked` 批次校验 `BATCH_EMPTY/BATCH_TOO_LARGE`（`MAX_BATCH=18`） | `test_batch_size_bounds`、`test_eighteen_all_compatible_intents_match_then_concurrent_confirm` |
| 寻找互不重叠的二人/三人闭环，每人交出一件并收到接受的乐器 | `find_best_cycle_solution` 枚举 2 环与 3 环双向、位掩码 DP 求不相交环集合 | `TestMatchingOptimizer` 6 例（含 60 组随机图对暴力 oracle）、`test_one_batch_emits_disjoint_two_and_three_rings` |
| 先最大化换成人數，再按登记序列优先早组，再按换入实物编号序列字典序 | 三级目标编码进 DP（覆盖 → `sub_code` 登记秩成员码 → `recv_code` 实物秩数位码） | `test_max_coverage_precedes_...`、`test_tie_break_prefers_earlier_registration_sequence`、`test_three_cycle_both_orientations_lex_min_received_sequence` |
| 只使用当前有效、尚无待确认方案的意向 | 撮合时过滤 `PENDING/ring_id`、非 ACTIVE、跨周、持仓不符等并回 `skipped` | `test_match_uses_only_eligible_intents_and_filters_pending` |
| 各环分别待确认；凭凭据查看/确认，只见自己交出与换入的编号品类 | 每环独立 `plan`；`participant_plan_view` 私有投影；`confirm_plan` 验凭据与成员归属 | `test_two_cycle_confirm_views_settlement_and_privacy`、`test_rings_in_one_match_confirm_independently` |
| 末份确认与换手一并办成；此前各人仍持原物 | `_confirm_locked` 末确认在同一锁/同一持久化内调 `_settle_plan_locked` 移动 holdings、消耗意向 | `test_three_cycle_rotation_settles_each_received_item`、两种交错顺序用例、演示第 3 节 |
| 撤回/重报/归还/本周结束使相关待确认方案失效；余留意向可再撮合；旧确认不带入 | `_invalidate_plan_locked` 级联释放意向；`withdraw/reregister/accept_return/rollover_week` 四触发 | `TestInvalidationCascade` 5 例 |
| 其他环可独立办成 | 环状态独立；级联只影响含触发 tag 的环 | `test_cascade_in_one_ring_does_not_kill_other_rings`、`test_rings_in_one_match_confirm_independently` |
| 成交消耗意向；成交后可用换入物再次报名；已成交方案仍可查询 | 意向 `DEALT`；`holdings` 指向换入物；`my_view/get_plan` 永久返回 SETTLED | `test_dealt_intent_can_reregister_with_swapped_item_and_swap_back`、`test_match_replay...` |
| 开启互换的库在现有归还流程核对来件编号；只收当前应还实物；原始取货记录保留；结清原借用；回执退原押金 | `Locker.return_item(presented_item_id, request_id)` → `ExchangeService.accept_return`；RETURN 事件/回执加 `original_instrument_id/swap_deal_id`（白名单同步）；Payment 不变 | `TestExchangeReturnIntegration` 6 例、`TestExchangeBoundaryAndAudit`；演示第 4 节 |
| 互换不产生新开柜/押金收退；不交出他人凭据/代号/身份；付款端仅凭本人回执退款 | 无 borrow/claim/payment 调用；视图投影与磁盘禁词扫描；Payment 源码隔离不变 | `test_swap_settlement_creates_no_openings_or_money_movement`、`test_exchange_store_has_no_identity_surface`、`TestExchangeBoundaryAndAudit`、原 `TestPaymentBoundaryAndRefund` 全绿 |
| 未开启互换沿用现有操作 | 柜未 `enable_exchange` 时走旧分支（不校验编号、回执字段不变） | `test_disabled_library_keeps_legacy_return_operation`；原 29 例 + `run_demo.py` 全绿 |
| 重叠操作可按一个先后顺序解释；响应丢失/重启重送同操作得原结果；同号改内容拒绝；不能再次交割/收件 | 服务锁全序 + `IdempotencyStore`（请求号→op/内容哈希→原响应，持久化 JSON）；`ExchangeService.restart`/`World.restart_exchange`；柜端归还同样幂等 | `TestIdempotencyRestartAndOrdering` 5 例、`TestExchangeConcurrency` 3 例、`TestExchangeDemoScript` |

## 预约备货功能（本次新增）：需求 → 实现 → 测试 追溯矩阵

完整协议/报文/算法说明见 [`docs/RESERVATION.md`](docs/RESERVATION.md)；后端统一入口为
`ReservationService.call({"op": ..., "request_id": ...})`（`anonlocker/reservation.py`），
实物领取走柜机 `Locker.reserved_pickup(...)`。

| 题目要求 | 实现位置 | 自动化验证 |
|---|---|---|
| 校方录入两柜在库实物编号和品类 | `ReservationService.register_inventory`（`reservation_state.json.items`，编号为键、含 `category/location`）；品类冲突 `INVENTORY_CATEGORY_CONFLICT` | `TestSetupAndValidation.test_inventory_registration_and_idempotent_reregister`、`test_inventory_category_conflict`；演示第 1 章 |
| 录入本周车次：起讫柜、出发/计划到达时隙、最多件数，品类共用车位 | `register_trip(s)` 校验（A/B 起讫不同、`0≤depart<arrive`、`capacity≥1`）；规划器每条车次单一边载计数不分品类 | `test_trip_spec_validation`、`test_duplicate_trip_id_and_batch_atomicity`；`TestPlanner.test_capacity_is_shared_across_categories`、`test_concurrent_bookings_never_exceed_shared_trip_capacity` |
| 学生凭仍可领用的本周凭据约定柜/品类/尚未开始的时隙；每张凭据同时仅一单 | `_auth_credential`（发放处签名+周）+ Verifier 吊销检查；`slot>current_slot`（`SLOT_NOT_FUTURE`）；`tag_order` 活跃单唯一（`ORDER_EXISTS`）；已 FULFILLED 票不可再约 | `TestBookingAdmission` 7 例（含伪造/跨周、未知品类、一单/凭据、取消后再约） |
| 只有能为新旧有效预约同时找到备货安排时才接新单 | `_create_locked` 以「全部 ACTIVE + 新单」调 `solve_arrangement`；失败 `ORDER_PLAN_INFEASIBLE` 且不建单/不耗 seq/不改旧装载 | `test_new_order_rejected_when_no_plan_for_all_orders`、`test_booking_creates_order_and_concrete_arrangement`；演示第 1 章小戴被拒 |
| 缺乐器的柜利用两柜定时运输提前备货；规划具体到实物编号与车次路由 | 纯函数 `solve_arrangement`/`enumerate_item_routes`：在库资源 + scheduled 时间扩展图（同槽等号可衔接、多腿中转）+ 回溯去重实物/容量；输出 assignment 与 `trip_loads` 并应用到车次 `planned_load` | `TestPlanner` 12 例（含 120 组随机对独立暴力 oracle）；`test_booking_creates_order_and_concrete_arrangement` |
| 手上尚未归还的乐器不计入备货 | 实物状态 `OUT/PICKUP_HELD/WALKIN_HELD` 不进规划资源；只有 `IN_STOCK` 与可用 `IN_TRANSIT` 参与 | `test_local_stock_needs_no_transport...`、`TestWalkInAndReturn`、随机 oracle 状态覆盖 |
| 允许预约人取消；取消凭据与超过预约时隙也释放预约 | `cancel_reservation`；`Issuer.cancel_student` 末尾钩子 `on_credential_revoked`；`advance_slots/set_current_slot` 扫描过期单置 `EXPIRED`；三者均清分配并重排 | `TestCancellationAndRevocation` 3 例、`TestExpiryAndProtection.test_order_expires...`；演示第 2 章 |
| 已发出的实物照常收货 | DEPARTED manifest 为固定腿，取消/过期只影响未发车安排；`receive_trip` 对已发班次照常入库 | `test_depart_and_receive_each_happen_once_with_replay`、`chapter_release`/第 3c 章 |
| 柜员看到待发车次当前装载清单和每班实收情况 | `ReservationService.board()`（`current_load`=SCHEDULED 的 planned / 已发的 manifest、`actual_received`、`load_count/capacity/overdue/eta_history`、分柜分品类库存） | `test_board_shows_loads_stock_and_orders`、`TestTripLifecycle` 实收断言；演示第 1/3 章看板输出 |
| 发车时确认整份装载清单，实物自此离开起始柜 | `depart_trip`：校验全部清单件 `IN_STOCK` 于 origin 与容量；快照 `manifest`；件置 `IN_TRANSIT/trip_id`；签名 `TRIP_DEPARTED` | `test_depart_confirms_whole_manifest_and_moves_items`、`test_capacity_exceeded_on_confirmed_load_rejected` |
| 目标柜确认收下该班来件后才能交给学生或装上下一班；同一班发出、收下各一次 | `receive_trip` 置 RECEIVED、件入 destination `IN_STOCK`；`prepare_pickup` 与下一班 `depart_trip` 都只认真实 `IN_STOCK`；状态 CAS + 请求号幂等保证各一次 | `test_depart_and_receive_each_happen_once_with_replay`、`test_receipt_must_match_manifest`、`TestReservedPickup` 在途失败用例；`test_concurrent_depart_confirms_exactly_once` |
| 一班到点未发，时隙过去后不能再用；校方可出发前取消一班 | 扫描 `depart_slot<current` 的 SCHEDULED → `MISSED`；`cancel_trip` 仅 SCHEDULED 且未过窗；两者触发保护重排 | `test_depart_after_window_marks_missed_and_rejects`、`test_cancel_scheduled_trip_before_departure`、`test_cancel_trip_reprotects`；演示第 3a/3b 章 |
| 为已出发未收下的车班登记更晚计划到达时隙 | `update_trip_eta`（仅 DEPARTED、新时隙必须更晚、留 `eta_history`）并重排 | `test_eta_update_requires_later_slot_and_records_history`、`test_eta_update_can_restore_feasibility`；演示第 3c 章 |
| 变化时按新条件重新备货；无法兑现时按接单先后保住仍能与已保住订单共同兑现的预约，其余标记无法兑现并告知 | `_reprotect_locked`：ACTIVE 按 seq 排序，贪心 `solve(kept+[o])`，失败者 `UNFULFILLABLE` + `notice` + 签名事件；`my_view/get_order` 私有告知投影 | `test_greedy_protection_keeps_earlier_orders_in_acceptance_order`、`test_all_orders_unfulfillable...`、`test_cancel_trip_reprotects`；演示第 3 章 |
| 计划到达与领用或下一趟出发同 slot 可排程，实际先收货 | 路由/订单约束用 `arrival ≤ slot` 与 `prev_arrive ≤ next_depart`（等号允许）；操作层收货先行 | `test_same_slot_arrival_equals_pickup_allowed`、`test_chain_transfer_same_slot_departure_allowed`、`chapter_intransit`（同槽未收即失败、收货后成功） |
| 超过预计到达仍未收到的来件，只有补登记新 ETA 或实际收下后才能重新计入备货 | `enumerate_item_routes` 对 `now>arrive` 的 DEPARTED 件返回无路由；ETA 更新改有效到达；receive 转 IN_STOCK | `test_overdue_fixed_shipment_excluded_until_eta`、`test_eta_update_can_restore_feasibility`；演示第 3c/4 章 |
| 持有效预约学生按约定时隙到约定柜领用；也可取消后走现场领用 | `Locker.reserved_pickup`（时隙/柜/归属校验 + 柜机端点）；`Student.walkin_borrow_at` → `Locker.borrow(category=)` 备货门；活跃预约拦现场 | `TestReservedPickup` 7 例、`TestWalkInAndReturn`；演示第 4/5 章 |
| 成功领用沿用防双领与开柜核账 | 准备通过后才调 `Verifier.claim`（tag CAS）；以规划编号开柜并写带 `reservation_id` 的签名 BORROW WAL/outbox；`complete_pickup`；`cross_audit` | `test_happy_pickup_uses_claim_wal_and_audit`、`test_pickup_request_replay_opens_once`；原 72 例防双领机制继续全绿 |
| 到件还在路上时领用失败不能用掉周凭据 | `prepare_pickup` 的 `GOODS_NOT_ARRIVED` 在 claim 之前返回；测试断言无 claim；收货后新请求号重试成功 | `test_goods_in_transit_failure_does_not_consume_credential`；演示第 4 章 |
| 试点柜现场只交付在库实物，取走后仍须能兑现其他有效预约 | `authorize_walkin` 逐候选做「移除该件后对全部 ACTIVE 预约求解」，首个可行候选才持货并应用余留规划；否则 `WALKIN_RESERVATION_CONFLICT`/`NO_AVAILABLE_INSTRUMENT`，均在 claim 前 | `test_walkin_takes_stock_and_preserves_reservations`、`test_walkin_that_would_break_reservation_rejected_then_cancel_allows`、`test_credential_with_active_reservation_cannot_walkin` |
| 归还按来件实际编号入收件柜库存，包括经过互换后归还的实物 | `Locker.return_item` → `ReservationService.accept_returned_item(实际编号, 收件柜, return_event_id)`（幂等 upsert）；与 `ExchangeService.accept_return` 的换后当前应还物核对串联 | `test_return_stocks_actual_item_at_receiving_cabinet`、`test_return_after_exchange_swap_stocks_swapped_item`（含回执退款）；演示第 6 章 |
| 发车/收货/领用/归还/调整备货重叠时按一套一致业务顺序解释 | 服务锁全序 + 各线性化点（prepare/claim/accept_return/depart/receive）+ 锁序约束；并发测试 | `TestReservationConcurrency` 2 例；既有 `TestExchangeConcurrency`/交错顺序用例；`docs/RESERVATION.md` §11 |
| 柜机或备货服务重启、响应丢失后重试同一笔业务不能再次搬运/开柜/入库；待到件与有效预约不丢 | 预约状态/事件/请求号全部原子持久化；`ReservationService.restart`、`World.restart_reservation/locker`；柜端 `pickup_requests.json` 幂等 + WAL 恢复分支 + `reconcile_with_lockers` | `test_pickup_request_replay_opens_once`、`test_restart_both_services_then_replay_pickup`、`TestBoundaryAndDemo.test_demo_script...`；隔离模式 131 例全绿 |
| 继续使用模拟柜机和现有匿名边界；预约人只看自己订单；柜端不收学生身份；付款端不能枚举匿名预约或借用 | 预约存储仅 tag/编号/时隙且磁盘禁词扫描；逐人投影；`boundary.inspect_boundary` 新增预约三项检查与源码隔离；Payment 不变且无枚举 API | `test_student_views_are_private_projections`、`test_reservation_store_has_no_identity_surface`、`test_full_world_passes_boundary_inspection`；原 `TestPaymentBoundaryAndRefund` 全绿 |
| 提供后端调用入口与可复跑测试 | `ReservationService.call` 16 个 op 的 HTTP 同构入口（`docs/RESERVATION.md` §3 目录）；`run_reservation_demo.py`（80 检查）；`tests/test_reservation.py`（59 例）；`make reservation-demo` / `python3 run_tests.py` | 本矩阵全部用例 + `TestBoundaryAndDemo.test_demo_script_exits_zero_and_prints_success` |

## 安全说明与边界（诚实声明）

- 本系统是**协议级模拟**：所有“网络服务”在单进程内以线程安全对象 + 持久化文件实现，消息均为规范化 JSON + Ed25519 签名（与真实 HTTP 部署的报文同构，替换传输层即可）。
- 信任模型中**发放处是显式可信的学校端**（题目本来就规定它知道身份与押金）；匿名性针对柜端、核验服务、付款端以及仅拿到这些视图的旁观者。
- Ed25519 实现经过 RFC 8032 向量与 OpenSSL 双向互验，但生产环境应改用 `cryptography`/`libsodium` 等审计库与 HSM/密钥管理；`anonlocker/ed25519.py` 的 `KeyPair` 接口与报文 hex 格式就是为此预留的替换点。
- 模拟未覆盖：真实物理柜控制、回执在学生间转移的社交攻击、发放处自身被攻破（它持有身份映射）、跨进程/跨主机的分布式一致性（当前用单服务锁 + 原子文件写建模 CAS）。详见 `docs/PROTOCOL.md` 的威胁模型节。
