# zotbatch

[![CI](https://github.com/hhxx1999/zotbatch/actions/workflows/ci.yml/badge.svg)](https://github.com/hhxx1999/zotbatch/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/hhxx1999/zotbatch)](https://github.com/hhxx1999/zotbatch/releases)
[![License](https://img.shields.io/badge/license-MIT%20%2B%20AGPL--3.0-blue)](./LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.12%20%7C%203.13-blue)](./pyproject.toml)
[![Zotero](https://img.shields.io/badge/Zotero-7%20%2F%208%2B-orange)](https://www.zotero.org/)

**面向 Zotero 7/8+ 的 Agent-First 批量文献 PDF 导入引擎。**  
通过确定性五步流水线（`scan → resolve → plan → import → report`），解决**中英文混合、无 DOI、学位论文、行业报告与扫描件 PDF** 的高精度元数据补全、嵌套目录转分类、**存储副本（Stored）与本地链接（Linked）**双模式安全入库、查重预检、断点续传与一键回滚，并原生内置 **CLI JSON 契约 + stdio MCP Server + Agent `SKILL.md`**。

[English README](./README.md) · [架构设计](./docs/architecture.md) · [Agent 与 MCP 集成指南](./docs/agent-integration.md) · [Bridge 插件说明](./zotero-bridge/README.md)

---

## 为什么做 `zotbatch`？

把几百篇历史文献 PDF 直接拖进 Zotero，经常遇到四个顽疾：
1. **无静默预检**：重复文献、元数据抓取失败全混在库里，事后极难排查与撤销；
2. **中文与无 DOI 文献识别率低**：知网/硕博论文/行业报告/扫描件容易变成无作者“裸 PDF”；
3. **外部脚本能力受限**：Zotero 7 原生本地 `/api/` 是只读的，而原生 Connector 接口不支持自动建多层嵌套分类和 `Linked` 外部链接附件；
4. **AI Agent 难以可靠调用**：缺少确定性 CLI、JSON 契约、退出码规范和 MCP 工具封装。

`zotbatch` 采用**混合架构（绝不直接写 `zotero.sqlite`）**解决上述问题：

```mermaid
flowchart LR
    A[本地多级 PDF 目录] --> B[zotbatch scan\nSHA-256 指纹 + 文本 + 标识提取]
    B --> C[zotbatch resolve\nCrossRef / OpenAlex / arXiv\nPubMed / 中文启发式 / 可选 LLM]
    C --> D[zotbatch plan\n干跑预检 + Zotero 本地库查重]
    D --> E{三种可插拔入库后端}
    E -->|完整能力| F[ZotBatch Bridge .xpi\n嵌套分类 + Stored/Linked + 批次回滚]
    E -->|零插件| G[Zotero Connector\n127.0.0.1:23119 Stored]
    E -->|零插件离线| H[BibTeX + 清单导出\nZotero 原生导入]
    F & G & H --> I[JSON / Markdown / CSV 审计报告\n+ JSONL 断点续传]
```

---

## 核心特性

- **多源元数据瀑布流**：CrossRef（DOI）→ OpenAlex（DOI + 中英文标题模糊检索）→ arXiv → PubMed → 内置中英文首页/文件名启发式解析（识别中文硕博学位论文、报告等）→ 可选 OpenAI 兼容 LLM 兜底与外部 OCR Hook。
- **导入前干跑与双层查重**：同时检查**批内重复**（SHA-256 文件内容指纹、DOI、标题+年份）和 **Zotero 现有库重复**（读取 Zotero 7/8 只读 Local API `127.0.0.1:23119/api/`）。
- **Stored / Linked 双模式 + 嵌套目录转分类**：完美适配 Zotero 默认存储（`--mode stored`）以及坚果云 / OneDrive / WebDAV 外部链接文件夹工作流（`--mode linked`）。
- **三种后端渐进使用**：零插件即可用 `connector` 或 `bibtex`；安装约 430 行可审计源码（AGPL-3.0-or-later）的 `zotbatch-bridge.xpi` 后解锁嵌套分类、Linked 链接与一键回滚。
- **幂等续传与可逆回滚**：每批自动打 `zotbatch:batch-<id>` 标签，支持 `--resume` 断点续传；回滚通过 Zotero 官方 `trashTx` 移入回收站，绝不永久删数据。
- **AI Agent 原生友好**：所有子命令支持 `--json` 与确定性退出码（`0` 成功、`2` 需复核/部分失败、`1` 致命错误），自带零额外依赖的 stdio MCP Server（`zotbatch mcp`）与 [`SKILL.md`](./skill/zotbatch/SKILL.md)。

---

## 三种入库后端对比

| 能力 | `bridge`（轻量 `.xpi` 插件） | `connector`（零插件） | `bibtex`（零插件离线） |
| :--- | :---: | :---: | :---: |
| 支持 Zotero 7/8+ | 支持 | 支持 | 支持 |
| `stored` 存储副本模式 | 支持 | 支持 | 支持（通过 Zotero 导入） |
| `linked` 本地链接模式（WebDAV/网盘） | **支持** | 不支持 | 支持（附带路径清单） |
| 本地子文件夹 → Zotero 嵌套分类树 | **支持** | 仅入当前选中分类 | 写入 keywords 标签 |
| 一键按批次安全回滚至回收站 | **支持** | 按批次标签手动删 | 不适用 |
| 是否要求 Zotero 正在运行 | 是 | 是 | 否（离线可用） |

> 需要「DOI 清单 → OA PDF → Zotero 入库」的完整脚本？见 [`examples/literature-pipeline`](./examples/literature-pipeline)。

---

## 快速开始

### 1. 安装 CLI

```bash
pip install -e .
# 可选：安装 PyMuPDF 加速 PDF 文本解析
pip install -e ".[fast]"
```

> **尚未发布到 PyPI。** 从源码安装：`pip install git+https://github.com/hhxx1999/zotbatch@main`

### 2. （推荐）构建并安装轻量 Zotero 7/8 Bridge 插件

```bash
python scripts/build_xpi.py
```

在 Zotero 7/8 中：**工具 → 插件 → 右上角齿轮 → Install Plugin From File...**，选择生成的 `dist/zotbatch-bridge.xpi`。

检查连通状态：

```bash
zotbatch status --json
```

### 3. 先干跑预检（默认安全模式）

`zotbatch run` 默认只做 **dry-run**，不会写入 Zotero，会在 `.zotbatch/` 下生成可审阅的计划与 Markdown/JSON 报告：

```bash
zotbatch run ./papers \
  --mode stored \
  --root-collection "文献库/2026"
```

### 4. 确认无误后正式执行导入

```bash
zotbatch run ./papers \
  --execute \
  --backend bridge \
  --mode linked \
  --root-collection "文献库/2026" \
  --resume \
  --json
```

如果暂不安装插件，也可以直接用零插件后端：

```bash
# 走 Zotero 原生 Connector（仅 stored 模式，入当前选中分类）
zotbatch run ./papers --execute --backend connector --mode stored

# 离线导出标准 BibTeX + 附件路径清单
zotbatch run ./papers --execute --backend bibtex --offline
```

### 4b. 让 Zotero 自己识别 PDF（`--backend connector --recognize`）

加 `--recognize` 后，每篇 PDF 会作为**独立附件**上传，由 Zotero 自带的「自动识别 PDF」管线回填
题录（标题、作者、DOI、期刊）——能识别的 PDF 不需要我们另做元数据查询：

```bash
zotbatch run ./papers --execute --backend connector --recognize --mode stored
```

行为说明：

- Zotero 自己建父条目；报告里会尽量回填它的 item key（通过本地 API 反查）。
- 识别失败时（Connector 返回 `204`），PDF 留在库中成为顶层附件，该行记 `needs_review`；
  **不会重复上传同一份 PDF**，所以识别失败不会产生重复条目。
- 上传超时或返回 `5xx` 时结果未知：该行记 `needs_review`，**不重试**（PDF 可能已经入库）。
  只有明确的 `404/405/501`（端点不存在、什么都没存下）才回退到 `saveItems + saveAttachment`。
- 这样建出的条目**没有** `zotbatch:batch-*` 标签（条目是 Zotero 建的），`zotbatch rollback`
  删不掉；需要按批次回滚时请用 `--backend bridge`。
- 识别失败会留一个顶层 PDF 附件；重跑前先清掉，否则重跑会再传一份。
- 用的是 Zotero 自带 Connector 服务（`127.0.0.1:23119/connector/...`，官方连接器同款），
  不是公开 Web API；若将来 Zotero 删掉这个端点，会自动回退到 `saveItems + saveAttachment` 常规路径。

### 5. 一键安全回滚（Bridge 后端）

```bash
zotbatch rollback <batch_id> --dry-run
zotbatch rollback <batch_id>
```

---

## 面向中文 / 无 DOI / 扫描件的可选增强

参考 `.env.example` 按需通过环境变量开启（严禁硬编码密钥）：

```bash
# 可选：任意 OpenAI 兼容接口（用于低置信度 PDF 的结构化元数据兜底）
export ZOTBATCH_LLM_BASE_URL="https://api.openai.com/v1"
export ZOTBATCH_LLM_API_KEY="sk-..."
export ZOTBATCH_LLM_MODEL="gpt-4o-mini"

# 可选：外部 OCR 命令（程序自动安全替换 {pdf}，不使用 shell=True）
export ZOTBATCH_OCR_CMD="tesseract {pdf} stdout -l chi_sim+eng"

zotbatch run ./中文与扫描文献 --llm --json
```

---

## 接入 AI Agent / MCP

在支持 MCP 的客户端（Claude Code、Cursor、WorkBuddy、Antigravity 等）中配置：

```json
{
  "mcpServers": {
    "zotbatch": {
      "command": "zotbatch",
      "args": ["mcp"]
    }
  }
}
```

也可以直接加载本仓库自带的 Agent 技能文件：[`skill/zotbatch/SKILL.md`](./skill/zotbatch/SKILL.md)（详细命令参数见 [`skill/zotbatch/references/m1-commands.md`](./skill/zotbatch/references/m1-commands.md)）。

---

## 能力清单（v0.5.0）

- **只读 Zotero 仓库检查与分类体检**：`zotbatch library collections|list|health --json`
- **多源学术检索与合法 OA 拉取**：`zotbatch search "<关键词>"` 与 `zotbatch fetch <DOI|arXiv|标题>`（仅精确 DOI/arXiv/SHA-256 去重；标题相似仅标 `possible_duplicate` 不合并；付费墙条目打 `zotbatch:needs-pdf` 标签；`ZOTBATCH_PDF_HOOK` 默认关闭且强制白名单）
- **v0.5.0 集合整理**　先用 `zotbatch organize plan proposals.json` 核对库中差异，再用同一份原始提案运行 `zotbatch organize apply proposals.json --json` 离线预览。用户确认后加 `--execute` 写入。移除集合归属时，预览和执行都需要 `--allow-move`。apply 拒绝标签改动。保存返回的 `snapshotId`，确认后用 `zotbatch organize undo <snapshotId>` 立即恢复并检查冲突。快照仅在插件内存中保留最近 500 条，重启后失效。17 个 MCP 工具含 `zotbatch_organize_apply` 和 `zotbatch_organize_undo`。除 Bridge HTTP 外，`items/create` 仅 Python 客户端可用，`needs_pdf=True` 会将条目加入 `Needs PDF` 集合。
- **类 Obsidian 本地知识库与中文 FTS5 检索**：`zotbatch kb sync|overview|query|read|validate`（文件名锁定 `papers/<ZOTERO_ITEM_KEY>.md` 永不死链、YAML `aliases` 保留历史 citekey、按字段 SoT 无损保留手写精读区、独立 `state_dir` 默认 `<vault>/../.zotbatch-kb`、`trigram` 硬校验 + `<3` 字中文 `LIKE` 兜底）
- **本地 Web 审阅页**：`zotbatch web --plan plan.json --host 127.0.0.1 --port 0`（纯标准库，改目标集合 / 勾选跳过，导出 `plan.reviewed.json`，不改源 `plan.json`）
- **watch-folder 轮询**：`zotbatch watch --dir ./papers --once`（或 `--interval N`）—— 计算本地 PDF 哈希、JSONL 状态文件记录、内容去重、忽略非 PDF；`--execute` 把队列交给 `run` 流水线
- **CNKI / 万方本地题录导入**：`zotbatch cn import --source cnki|wanfang --file references.ris --out candidates.json`（只解析本地导出的 `.ris` / 编号 `[J]` 文本，`needs_pdf: true`，不联网）

> echemDB CSV/YAML 适配器已迁至 [electrochem-verify](https://github.com/hhxx1999/electrochem-verify) v0.3.0。安装可选依赖 `electrochem-verify[echemdb]` 后，使用 `python -m diagnose.echemdb convert|pair`。

### 版本、兼容性与插件卸载说明
- **版本**：Python 包为 `0.5.0`，Zotero Bridge XPI 保持 `0.4.0`（v0.3.0 起含 Bridge 写接口；插件源码即 `zotero-bridge/`，AGPL-3.0-or-later）。
- **兼容性边界**：支持 Zotero 7.0+（Bridge XPI 的 `strict_max_version: "10.*"` 为作者实测安装于 Zotero 10.0.10 后的适配记录）；当前覆盖本机 Agent（`127.0.0.1`），云端 Agent 的 Zotero Web API 写后端规划在 M3。
- **插件卸载路径**：在 Zotero 中进入 **工具 → 插件 → ZotBatch Bridge → 禁用或移除**，并按需删除 `~/.zotbatch/bridge-token.json` 即可完全回退。

---

## 路线图

- **v0.5.0（当前）** — CLI 和 MCP 新增集合整理 apply 与 undo，MCP 共 17 个工具。`items/create` 仅 Python 客户端封装。
- **v0.4.0** — Bridge 整理写入支持原子操作和幂等重试，完善输入校验与端口发现。Python 核心依赖仅保留 `pypdf`。
- **v0.3.0（M2）**：Bridge 写接口、`Needs PDF` 集合、本地 Web 审阅页、watch-folder 轮询、CNKI/万方本地导入；Python 包与 Bridge XPI 同为 `0.3.0`。
- **M1（v0.1.5）**：批量 PDF 流水线、只读检查/多源检索/只读整理 diff、知识库与 FTS5 检索、15 个 stdio MCP 工具（当时 XPI 为 `0.1.4`）。
- **下一步 / M3**：Zotero Web API 写后端（云端 Agent）；watch-folder 常驻守护（当前仅轮询）。

---

## 开源协议

本项目采用**双许可**：

- **Python 侧**（`src/`、`scripts/`、`tests/`、`skill/`）：[MIT](./LICENSE)
- **Zotero 插件侧**（`zotero-bridge/`，即 `.xpi` 的全部内容）：[AGPL-3.0-or-later](./zotero-bridge/LICENSE)
  插件运行在 Zotero 进程内、直接调用 `Zotero.*` 与 XPCOM，按 Zotero 的 AGPL 定位以同协议发布更稳妥；对应源码就是本仓库的 `zotero-bridge/` 目录。

### 商标与非官方声明

本项目是第三方开源工具，**与 Zotero 项目及其开发方 Corporation for Digital Scholarship 无隶属或背书关系**；Zotero 为其注册商标。

第三方依赖：`pypdf`（BSD-3-Clause），仅作为运行时依赖安装，本仓库不打包其源码。
