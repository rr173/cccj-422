# 社区学校匿名借用小乐器 —— 可运行协议模拟

一个**零第三方依赖**（Python 3.11 标准库；Ed25519 为内置 RFC 8032 实现，并与系统 OpenSSL 3 双向互验）的端到端模拟系统，完整实现题目要求的匿名凭据、每周一件、双柜并行防双领、同步吊销、掉线重启核账、归还回执退款与自定义信任边界。**只模拟开柜**，不驱动真实硬件。

## 快速运行

```bash
# 一键演示（中文叙事 + 48 项自动检查，约 2~5 秒，退出码 0 表示全部不变量成立）
python3 run_demo.py

# 完整测试套件（29 个 unittest 用例，含 12 轮同票竞抢压力、RFC 向量、OpenSSL 互验）
python3 run_tests.py
# 或： python3 -m unittest discover -s tests -v

# 隔离模式同样可跑（证明不依赖任何 site-packages）
python3 -I run_tests.py
```

演示与测试都在临时目录创建完整世界（各角色独立状态目录），结束后自动清理（测试）或打印目录（演示）。

## 目录结构

```
/workspace
├── run_demo.py              # 中文端到端叙事演示 + 48 项不变量检查
├── run_tests.py             # unittest 入口
├── requirements.txt         # 无第三方依赖说明
├── Makefile                 # make demo / make test / make check
├── README.md                # 本文件（含需求追溯矩阵）
├── docs/
│   ├── TRUST_BOUNDARY.md    # ★ 自定义信任边界：付款/核验/柜端/发放处 各见哪些字段
│   └── PROTOCOL.md          # 协议、消息格式、状态机、并发/崩溃论证、威胁模型
├── anonlocker/              # 模拟系统包
│   ├── ed25519.py          # RFC 8032 Ed25519（纯 stdlib，测试内嵌官方向量）
│   ├── codec.py             # 规范化 JSON + 签名信封 seal/open_seal
│   ├── storage.py           # 原子 JSON 写 + append-only JSONL/WAL
│   ├── clock.py             # 可推进的模拟周时钟
│   ├── protocol.py          # 消息工厂、原因码、字段白名单
│   ├── payment.py           # 付款端：押金台账、凭回执退款、防重放、无枚举接口
│   ├── issuer.py            # 发放处：身份/押金、每周签发、累积吊销、匿名借还台账
│   ├── verifier.py          # 在线校验服务：验签、吊销纪元、tag 原子 CAS 防双领
│   ├── locker.py            # 取货柜 A/B：WAL、模拟开柜、outbox、归还回执、重启核账
│   ├── student.py           # 学生端钱包/流程编排
│   ├── network.py           # 模拟链路（可掉线/注入失败）
│   ├── audit.py             # 三方核账 cross_audit
│   ├── boundary.py          # 信任边界可执行巡检 inspect_boundary
│   └── world.py             # 装配世界：独立密钥与独立状态目录
└── tests/
    └── test_system.py       # 29 个端到端/单元测试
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

## 安全说明与边界（诚实声明）

- 本系统是**协议级模拟**：所有“网络服务”在单进程内以线程安全对象 + 持久化文件实现，消息均为规范化 JSON + Ed25519 签名（与真实 HTTP 部署的报文同构，替换传输层即可）。
- 信任模型中**发放处是显式可信的学校端**（题目本来就规定它知道身份与押金）；匿名性针对柜端、核验服务、付款端以及仅拿到这些视图的旁观者。
- Ed25519 实现经过 RFC 8032 向量与 OpenSSL 双向互验，但生产环境应改用 `cryptography`/`libsodium` 等审计库与 HSM/密钥管理；`anonlocker/ed25519.py` 的 `KeyPair` 接口与报文 hex 格式就是为此预留的替换点。
- 模拟未覆盖：真实物理柜控制、回执在学生间转移的社交攻击、发放处自身被攻破（它持有身份映射）、跨进程/跨主机的分布式一致性（当前用单服务锁 + 原子文件写建模 CAS）。详见 `docs/PROTOCOL.md` 的威胁模型节。
