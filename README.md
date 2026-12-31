# PushLab

声明式多品类移动推送物料五阶段生成管线（`category × language × 10–20 sets`），聚焦 **901–903 推送文案** 与 **906 四尺寸图片（970×625 / 975×500 / 970×265 / 970×160）**，默认提供 WebUI 与 REST/SSE 工作台（`127.0.0.1:8770`）及确定性 CLI（`pushlab` / `pushlab2`）。

## 核心特性

- **五阶段严格串联、阶段内解耦**：`Stage 1 品类注册 -> Stage 2 参考池快照 -> Stage 3 混合双轨创意与不可变意图 -> Stage 4 分模型渲染与四引擎生图 -> Stage 5 像素收口、自动质检与交付包导出`。
- **混合双轨创意总监（R1）**：先锁定 6 维正交多样性骨架（画风 / 色板 / 机位 / 主体模式 / 场景 / 文案角度），再通过 1 次批量结构化 JSON 调用可配置文本 LLM 合成风格自洽的背景舞台、主体细节与原生文案；离线、超时或格式异常时按套无缝回退本地确定性引擎。
- **多源灵感 TTL 自动刷新（R2）**：支持季节日历（30d）、商店竞品复扫（21d）、Brave / Tavily REST 搜索（7d）、AI 自主发现（7d）与外部 MCP `signals ingest` 写入；统一 SQLite TTL 缓存，命中零重复联网。
- **风格驱动舞台与四引擎对等接入（R3）**：10 种视觉风格自带舞台、光照与对比度声明，移除硬编码素灰背景；`nano_banana_3`、`seedream55`、`gpt_image_26`、`codex_native` 通过统一插件契约接入，各自具备专属提示词渲染与规范校验器。
- **效率与安全门禁（R4）**：支持 `execution_mode="master_first"`（1 POST/套先筛 `exact_625` 母图，`expand` 按需 3 POST/套展开衍生尺寸）、跨套 Prompt Jaccard 去重自动修复、Gate 0 人工确认及 `DispatchLedger` 防盲目重放（`<=4 POST/set`）。
- **Emoji 策略（D9）**：906 创意与 901–903 奖励文案均允许合法标准 Unicode Emoji；HTML/Excel 导出阶段执行幂等单次数字实体编码，杜绝双重转义。

## 快速开始

### 1. 安装依赖

要求 Python `>= 3.12`。

```bash
pip install -e .
```

安装后同时提供 `pushlab` 与 `pushlab2` 两个 CLI 命令（内部 Python 包名保持 `pushlab2`）。

### 2. 配置与凭据

- 全部品类、地区、风格、CTA 预设、季节日历、灵感源与供应商配置均外置在 `config/` YAML 中，业务代码零硬编码。
- 所有 API 密钥与私密网关地址仅保存在本地加密保险库 `data/vault.enc`（AES-256-GCM，Windows 下配合 `.master.key.dpapi`）或环境变量中，**绝不写入 YAML、SQLite、日志或版本库**。

### 3. 常用命令

```bash
# 健康检查（品类、参考池、可用引擎）
pushlab --project-root . health --json

# 启动本地 WebUI + REST/SSE 工作台（默认 127.0.0.1:8770）
pushlab --project-root . serve --host 127.0.0.1 --port 8770

# 灵感信号查询 / 刷新 / 外部写入
pushlab --project-root . signals list --category-id wallpaper --region US
pushlab --project-root . signals refresh --category-id wallpaper --region US --language EN
pushlab --project-root . signals ingest --category-id wallpaper --region US --language EN --from-file signals.json

# 规划批次（默认不发起任何付费生图）
pushlab --project-root . plan --category-id wallpaper --language EN --set-count 10 --provider nano_banana_3 --execution-mode master_first

# 生成（必须显式传 --confirm-gate0 确认费用授权）
pushlab --project-root . generate --batch-id <batch_id> --confirm-gate0

# 展开 master_first 母图的衍生 3 尺寸
pushlab --project-root . expand --batch-id <batch_id> --confirm-gate0
```

## 目录结构

```text
PushLab/
├── config/                    # 声明式 YAML 配置与 JSON Schema
│   ├── _schemas/
│   ├── categories/            # 多品类定义（支持热重载）
│   ├── copy_pools/            # 分类原生文案池
│   ├── regions.yaml
│   ├── styles.yaml
│   ├── cta_presets.yaml
│   ├── providers.yaml
│   ├── seasonal_calendar.yaml
│   └── inspiration_sources.yaml
├── docs/
│   └── architecture-v2.md     # 七层架构与数据契约
├── skills/
│   └── pushlab-create/        # 跨 Agent 薄路由 Skill
├── src/pushlab2/
│   ├── core/                  # Layer 0: 错误、契约、配置、Vault、HTTP、Emoji
│   ├── storage/               # Layer 1: SQLite WAL 与 Repository
│   ├── stages/                # Layer 2: 参考池、灵感、创意总监、多样性与文案
│   ├── providers/             # Layer 3: 四插件、分模型提示词工程、账本与几何收口
│   ├── delivery/              # Layer 4: 交付包、Excel、HTML 预览与像素质检
│   ├── pipeline/              # Layer 5: 五阶段编排器
│   ├── api/                   # Layer 6: FastAPI REST/SSE 路由
│   ├── cli/                   # Layer 6: pushlab / pushlab2 CLI
│   └── web_static/            # 内置单页工作台静态资源
└── tests/                     # 单元、契约、架构依赖与全链路 E2E 测试
```

## 测试验证

```bash
python -X utf8 -m pytest tests -q
```

> 安全提醒：`data/`、`output/`、`*.enc`、`*.sqlite*`、`.master.key*`、`*.dpapi` 与 `.env` 均已加入 `.gitignore`，切勿提交至任何版本库。
