# PushLab v2 架构文档

Status: approved (2026-12-31)

## 1. 七层单向依赖架构（L0–L6）

为防止跨模块耦合，所有包严格遵循单向依赖，并由 `tests/test_layer_dependencies.py` 通过 AST 静态扫描强约束：

```mermaid
flowchart TD
    L6["Layer 6: api / cli"] --> L5["Layer 5: pipeline"]
    L5 --> L2["Layer 2: stages"]
    L5 --> L3["Layer 3: providers"]
    L5 --> L4["Layer 4: delivery"]
    L2 --> L1["Layer 1: storage"]
    L3 --> L1
    L4 --> L1
    L2 --> L0["Layer 0: core"]
    L3 --> L0
    L4 --> L0
    L1 --> L0
```

| 层级 | 包路径 | 允许依赖 | 禁止事项 |
| :--- | :--- | :--- | :--- |
| Layer 0 | `pushlab2.core` | 仅标准库与第三方基础库 | 禁止导入其他 `pushlab2.*` 包 |
| Layer 1 | `pushlab2.storage` | `core` | 禁止导入 `stages`/`providers`/`delivery`/`pipeline`/`api`/`cli` |
| Layer 2 | `pushlab2.stages` | `core`, `storage` | 禁止互导 `providers`/`delivery` |
| Layer 3 | `pushlab2.providers` | `core`, `storage` | 禁止互导 `stages`/`delivery`；`plugins/*` 兄弟插件禁止互导 |
| Layer 4 | `pushlab2.delivery` | `core`, `storage` | 禁止互导 `stages`/`providers` |
| Layer 5 | `pushlab2.pipeline` | `core`, `storage`, `stages`, `providers`, `delivery` | 禁止导入 `api`/`cli` |
| Layer 6 | `pushlab2.api`, `pushlab2.cli` | 全部下层 | 不承担底层业务规则硬编码 |

## 2. 五阶段管线

```mermaid
flowchart LR
    S1["Stage 1<br/>参考池快照"] --> S2["Stage 2<br/>灵感信号提取"]
    S2 --> S3["Stage 3<br/>CreativeIntent（不可变）"]
    S3 --> S4["Stage 4<br/>Prompt 渲染与插件生图"]
    S4 --> S5["Stage 5<br/>后处理、导出与审计交付"]
```

- **不可变契约**：Stage 3 输出冻结的 `CreativeIntent`（含 SHA-256 `fingerprint`），Stage 4 不得回写改写创意本体。
- **双几何模式**：Stage 4 插件按自身能力在 `exact_ratio` 与 `safe_band_extract` 间路由；`nano_banana_3` 初始处于 `probe_pending`。
- **预算与幂等**：单套物料最多 4 次付费 POST（`max_calls_per_set: 4`）；所有外发调用必须先在 `dispatch_ledger` 以 `UNIQUE(run_id, intent_id, spec_key)` 原子占位，网络超时标记 `uncertain`，严禁盲目重放。

## 3. SQLite WAL 9 表结构

数据库默认启用：
`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=30000; PRAGMA foreign_keys=ON;`

| 表名 | 用途 | 关键约束/索引 |
| :--- | :--- | :--- |
| `reference_pools` | 参考池元数据 | 主键 `pool_id`，按品类/地区索引 |
| `reference_apps` | 参考应用证据 | 外键 `pool_id -> reference_pools` |
| `reference_snapshots` | 参考池不可变快照 | 外键 `pool_id`，`snapshot_hash` |
| `inspiration_signals` | 灵感信号与支柱追踪 | 外键 `snapshot_id` |
| `creative_batches` | 批次计划、Gate 0 状态与运行参数 | 主键 `batch_id` |
| `creative_intents` | 不可变 `CreativeIntent` 与多样性签名 | 外键 `batch_id`，`(category_id, language, created_at)` 冷却查询索引 |
| `dispatch_ledger` | 外发调用防重放账本 | `UNIQUE(run_id, intent_id, spec_key)` |
| `delivery_assets` | 最终资产路径、哈希、像素观察报告 | 外键 `(intent_id, batch_id)` |
| `audit_logs` | 脱敏审计事件日志 | 按 `batch_id` 与 `created_at` 索引 |

## 4. 关键契约与安全红线

1. **零业务硬编码**：品类定义、语言地区、风格列表、CTA 预设、尺寸几何与供应商端点全部外置在 `config/`。
2. **凭据隔离**：`Vault` 使用 AES-256-GCM 信封加密存储至 `data/vault.enc`；主密钥来自 `PUSHLAB2_MASTER_KEY` 或 Windows DPAPI 封装文件。日志与异常统一经过脱敏，内存包装对象 `RedactedSecret` 的 `__str__`/`__repr__` 恒返回 `<REDACTED>`。
3. **遗留迁移兼容**：`core.vault.unprotect_pushlab_dpapi_file` 只读兼容旧版 PushLab DPAPI 文件格式（magic `PushLab-DPAPI\x01\x00`，entropy `PushLab current-user API credentials v1`，`CRYPTPROTECT_UI_FORBIDDEN=1`）。
4. **D9 Emoji 规范**：906 文案与 901–903 奖励文案均允许合理合法的 Unicode Emoji；仅在 HTML/Excel 导出边界调用 `encode_emojis_to_html_entities_once` 执行单次幂等数字实体编码。
5. **退出码约定**：
   - `0` (`EXIT_OK`): 正常完成
   - `10` (`EXIT_WAITING_HUMAN`): 等待人工确认（如 Gate 0）
   - `20` (`EXIT_VALIDATION_BLOCKED`): 前置校验拦截
   - `30` (`EXIT_UNCERTAIN`): 外发状态不确定（禁止自动重放）
   - `1` (`EXIT_SYSTEM_ERROR`): 未预期系统异常
