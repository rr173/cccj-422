# 社区学校匿名借用小乐器 —— 可运行协议模拟

一个**零第三方依赖**（Python 3.11 标准库；Ed25519 为内置 RFC 8032 实现，并与系统 OpenSSL 3 双向互验）的端到端模拟系统，完整实现题目要求的匿名凭据、每周一件、双柜并行防双领、同步吊销、掉线重启核账、归还回执退款与自定义信任边界。**只模拟开柜**，不驱动真实硬件。

在原有匿名借用服务之上，本仓库新增了**排练中途的乐器互换入口**（二人对换 / 三人轮换，详见 [`docs/EXCHANGE.md`](docs/EXCHANGE.md)）：校方登记实物编号与品类，学生凭本周匿名凭据以手上实物报名、列愿换品类；后端在 ≤18 份意向中按「覆盖人数最多 → 登记序列最早 → 换入实物编号字典序最小」求互不重叠的 2/3 闭环；各环分环节凭凭据确认，末份确认与模拟换手同事务办成；撤回/重报/归还/换周使待确认方案失效并可再撮合；成交后按换到手的实物在开启互换的柜端走现有归还核对与本人回执退款；全链路请求号幂等、重启可重放、同号改内容拒绝。互换不新开柜、不收退押金、不向参与人泄露他人凭据/代号/身份。

## 快速运行

```bash
# 一键演示（中文叙事 + 50 项自动检查，约 2~5 秒，退出码 0 表示全部不变量成立）
python3 run_demo.py

# 互换功能端到端演示（80 项检查：2/3 环撮合与字典序裁决、分环确认即换手、
# 换入物归还与原押金退款、四类失效与再撮合、请求号幂等/重启、换周、边界巡检）
python3 run_exchange_demo.py

# 完整测试套件（72 个 unittest 用例：原 29 个 + 互换 43 个，含 18 意向上限并发、
# 60 组随机图对暴力撮合预言机、重启重放、两种归还/确认交错顺序、RFC 向量、OpenSSL 互验）
python3 run_tests.py
# 或： python3 -m unittest discover -s tests -v
# 只跑互换用例： python3 -m unittest tests.test_exchange -v

# 隔离模式同样可跑（证明不依赖任何 site-packages）
python3 -I run_tests.py
```

演示与测试都在临时目录创建完整世界（各角色独立状态目录），结束后自动清理（测试）或打印目录（演示）。

## 目录结构

```
/workspace
├── run_demo.py              # 中文端到端叙事演示 + 50 项不变量检查（原借用流程）
├── run_exchange_demo.py     # ★ 互换（二人/三人）端到端叙事演示 + 80 项检查
├── run_tests.py             # unittest 入口（discover tests/test_*.py，共 72 例）
├── requirements.txt         # 无第三方依赖说明
├── Makefile                 # make demo / make exchange-demo / make test / make check
├── README.md                # 本文件（含需求追溯矩阵）
├── docs/
│   ├── TRUST_BOUNDARY.md    # ★ 自定义信任边界：付款/核验/柜端/发放处 各见哪些字段
│   ├── PROTOCOL.md          # 协议、消息格式、状态机、并发/崩溃论证、威胁模型
│   └── EXCHANGE.md          # ★ 互换协议、后端入口/报文目录、撮合裁决、幂等与线性化、用法
├── anonlocker/              # 模拟系统包
│   ├── ed25519.py          # RFC 8032 Ed25519（纯 stdlib，测试内嵌官方向量）
│   ├── codec.py             # 规范化 JSON + 签名信封 seal/open_seal
│   ├── storage.py           # 原子 JSON 写 + append-only JSONL/WAL
│   ├── idempotency.py       # ★ 请求号幂等台账：同号同内容返回原结果，同号改内容拒绝
│   ├── clock.py             # 可推进的模拟周时钟
│   ├── protocol.py          # 消息工厂、原因码、字段白名单（含互换原因码/新回执字段）
│   ├── payment.py           # 付款端：押金台账、凭回执退款、防重放、无枚举接口
│   ├── issuer.py            # 发放处：身份/押金、每周签发、累积吊销、匿名借还台账
│   ├── verifier.py          # 在线校验服务：验签、吊销纪元、tag 原子 CAS 防双领
│   ├── locker.py            # 取货柜 A/B：WAL、模拟开柜、outbox、归还回执、重启核账；
│   │                        #   ★ 开启互换后在现有归还流程核对来件实物编号（请求号幂等）
│   ├── exchange.py          # ★ 互换后端：目录/意向/确定性 2-3 环撮合 DP/分环确认/
│   │                        #   末份确认即换手交割/四类失效级联/归还核对/换周/统一 call 入口
│   ├── student.py           # 学生端钱包/流程编排（★ 互换报名/撤回/重报/确认/按实物归还）
│   ├── network.py           # 模拟链路（可掉线/注入失败）
│   ├── audit.py             # 三方核账 cross_audit
│   ├── boundary.py          # 信任边界可执行巡检 inspect_boundary（含互换存储面）
│   └── world.py             # 装配世界：独立密钥与独立状态目录（★ enable_exchange/restart_exchange）
└── tests/
    ├── test_system.py       # 原 29 个端到端/单元测试
    └── test_exchange.py     # ★ 互换 43 个测试（撮合预言机、并发、重启、交错顺序、边界）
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

## 安全说明与边界（诚实声明）

- 本系统是**协议级模拟**：所有“网络服务”在单进程内以线程安全对象 + 持久化文件实现，消息均为规范化 JSON + Ed25519 签名（与真实 HTTP 部署的报文同构，替换传输层即可）。
- 信任模型中**发放处是显式可信的学校端**（题目本来就规定它知道身份与押金）；匿名性针对柜端、核验服务、付款端以及仅拿到这些视图的旁观者。
- Ed25519 实现经过 RFC 8032 向量与 OpenSSL 双向互验，但生产环境应改用 `cryptography`/`libsodium` 等审计库与 HSM/密钥管理；`anonlocker/ed25519.py` 的 `KeyPair` 接口与报文 hex 格式就是为此预留的替换点。
- 模拟未覆盖：真实物理柜控制、回执在学生间转移的社交攻击、发放处自身被攻破（它持有身份映射）、跨进程/跨主机的分布式一致性（当前用单服务锁 + 原子文件写建模 CAS）。详见 `docs/PROTOCOL.md` 的威胁模型节。
