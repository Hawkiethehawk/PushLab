# 变更记录

## 2026-12-31 初始公开版发布（PushLab v2 净室重构架构）

- **目标仓库**：`Hawkiethehawk/PushLab`（`main` 分支，**PUBLIC** 公开仓库），维护标签：`patch-20261231-122020`。
- **发布性质**：按非版本对象首次公开推送，不调整包版本号（`pyproject.toml` 保持 `2.0.0a1`）。
- **核心架构与能力**：
  - **七层单向架构与五阶段管线**：`core -> storage -> stages -> providers -> delivery -> pipeline -> api / cli`，由 AST 静态测试守护；严格串联参考池冻结、混合双轨创意合成、不可变 `CreativeIntent`、四引擎分模型渲染与生图、像素收口与交付包导出。
  - **混合双轨创意总监（R1）**：先锁定 6 维正交多样性骨架，再单次批量调用可配置文本 LLM 合成风格自洽的背景舞台、主体细节与原生文案；离线或异常时按套无缝回退本地确定性引擎。
  - **多源灵感 TTL 自动刷新（R2）**：支持季节日历（30d）、商店竞品复扫（21d）、Brave / Tavily REST 搜索（7d）、AI 自主发现（7d）与外部 MCP `signals ingest`，统一 SQLite TTL 缓存。
  - **风格驱动舞台与四引擎对等接入（R3）**：10 种视觉风格自带舞台/光照/对比度声明；`nano_banana_3`、`seedream55`、`gpt_image_26`、`codex_native` 统一插件契约与专属提示词工程渲染器。
  - **效率、去重与安全门禁（R4）**：支持 `execution_mode="master_first"` + `expand` 按需展开衍生 3 尺寸、跨套 Prompt Jaccard 去重自动修复、Gate 0 确认、`DispatchLedger` 防盲目重放（`<=4 POST/set`），以及三 HTTP 插件脱敏错误摘要日志。
  - **CLI 与内置工作台**：同时暴露 `pushlab` 与 `pushlab2` 命令行入口（内部包名保持 `pushlab2`），内置 `127.0.0.1:8770` FastAPI + 单页 WebUI 工作台。
- **公开安全与脱敏**：
  - 清理遗留默认盘符路径、测试占位符与内部引用；`data/`、`output/`、`*.enc`、`*.sqlite*`、`.master.key*`、`*.dpapi`、`.env` 及私有导入 Skill 均严格排除在仓库之外。
  - 新增公开版 [`README.md`](README.md)、[`AGENTS.md`](AGENTS.md) 与 [`skills/pushlab-create/SKILL.md`](skills/pushlab-create/SKILL.md)。
- **本次真实验证结果**：
  - 全量测试（`python -X utf8 -m pytest tests -q`）：**70 passed, 1 warning in 102.88s**（Starlette 对 `httpx2` 的上游提示）。
  - 公开安全扫描（覆盖全部 125 份可发布文件）：**secret_like=0、internal_domain=0、win_drive_path=0**。
  - 可编辑安装与生产验活：`pip install -e . --no-build-isolation --no-deps` 通过；`pushlab health --json` 与 `http://127.0.0.1:8770/api/health` 均返回 HTTP `200`（`30` 品类 / `26` 参考池 / `117` 应用 / `4` 引擎 / `20` 项 Vault 密钥）。
