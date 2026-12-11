# AGENTS.md · zotbatch（Codex 开工前必读）

> 项目：Agent-first 批量 PDF 导入 Zotero 的 CLI ＋ 可选 Zotero 插件（zotbatch-bridge.xpi）。

## 1. 目标（这个项目要交出什么）

- 一句话：让 AI agent / 脚本把一批 PDF 安全、可回滚地导入 Zotero，并产出可复算的报告。
- 交付物：
  - `pip install` 可装的 CLI（`src/zotbatch`，入口 `zotbatch`）；
  - 可选的 Zotero 7/8+ 插件 `zotero-bridge.xpi`（`zotero-bridge/`）；
  - 测试（`tests/`）、README/README_ZH、CHANGELOG。
- 不在本期范围：不改 Zotero 本体；不做 Web API 写后端（M3）；不代用户决定「发不发版」。

## 2. 输入（开工前必须齐）

| 输入 | 来源 | 状态 |
|---|---|---|
| 任务卡 / 派单 | `引擎数据\.dsh\场景记忆\_共享记忆\收件箱\_派单\` | 按卡 |
| 仓库与基线 | 本目录（分支 main，先 `git status --short` + `git log -1`） | 有 |
| 判据 | `tests/` ＋ `.github/workflows/ci.yml` | 有 |

## 3. 怎么做（约定）

- 目录：源码 `src/zotbatch/`；测试 `tests/`；插件 `zotero-bridge/`；构建产物 `dist/`；临时文件放 `%TEMP%` 或 `工作区\_tmp\`，**不落仓库根、不落 C 盘根**。
- 技术栈（写死）：Python ≥3.10（CI 矩阵 3.10 / 3.12 / 3.13）、setuptools、`uv.lock`；bridge 测试用 Node 18+。
- 编码：所有文件 **UTF-8 无 BOM**；不要改换行风格（仓库混合过 CRLF/LF，改了会造假 diff）。
- 改动前：`git status --short` 取基线；**只改任务卡点名的文件**；不夹带任何未跟踪文件（`_run_preflight_real.js`、`src/zotbatch/identifiers.py`、`tests/test_review_regressions.py` 等）。
- 提交：一卡一提交；提交信息写「改了什么/为什么」；不 amend、不 force push。

## 4. 验收（机器可判，不认「我觉得」）

仓库根跑（本地 `.venv`；CI 用 `uv run --no-sync`）：

```
.venv\Scripts\python.exe -m mypy src          # exit 0
.venv\Scripts\python.exe -m pytest -q         # 56 passed（当前基线，不许减）
.venv\Scripts\python.exe -m ruff check src tests   # All checks passed
```

- 插件有改动时：`python scripts/build_xpi.py` 后与 `dist/` 逐字节一致（CI 有复现校验）。
- 反向用例（每卡至少一条）：把实现/注解改坏，对应闸必须 **exit 1**（例：去掉 `connector.py` 的 `cast` ⇒ `mypy src` exit 1）。

## 5. 不做什么

- 不改 `.github/workflows/*` 的闸口径；不删/跳过测试换绿；不 `# type: ignore` 绕闸；
- 不新增依赖（除非任务卡明确批准）；
- 不动未跟踪文件（`_产出.md`、`eval/mini_bench_30.jsonl`、`_run_preflight_real.js` 等）；
- 不 force push、不改历史、不打 tag、不发 Release（发版归 GitHub管理员）；
- 不擅自改版本号（`pyproject.toml` / `zotero-bridge/manifest.json` 由发版环节定）。

## 6. 踩坑记录（只追加）

- 2026-12-11：Windows 控制台常按 GBK 显示 UTF-8 内容 ⇒ 看到乱码先用 `Path(p).read_bytes().decode('utf-8')` 验证，别急着转码。
- 2026-12-11：`mypy` 必须在**仓库根**跑（读 `pyproject.toml` 的 `warn_return_any`）；在工作台根跑会假绿。
- 2026-12-11：CI 用 `uv run --no-sync`；本地 `.venv` 与锁文件不一致时以 CI 为准。
- 2026-12-11：PowerShell 把多行正文传给 CLI 会吃引号/反斜杠 ⇒ 用 `--file` 或 `--stdin`。
- 2026-12-11：`v0.2.0` 的 mypy 红只在仓库根复现（`connector.py:139/141` no-any-return）。
