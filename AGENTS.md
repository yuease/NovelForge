# NovelForge-Python 协作与工程规范

本文件为项目内所有 AI Agent（**Codex / GPT**、**Antigravity / Gemini**、**Claude Code**）共享的统一约束；OpenAI Codex CLI（`gpt-6.2-astra` / `gpt-6.2-sol`）会自动读取本文件。

## 1. 项目结构与红线

- `novel_forge/`：Python FastAPI + LangGraph 后端（写作流水线、模型网关、成书评估、修订 v2、总编工作台）。
- `web-gemini/`：React 19 + TypeScript + Vite + Tailwind v4 前端工作台。
- `tests/`：后端 `unittest` 单元与集成测试。
- `docs/`：工程笔记、问题清单与方案归档。
- `data/`：本地 SQLite 正式数据与配置文件（`novel-forge.sqlite3`、`workflow.sqlite3`、`editor-desk.sqlite3`、`revision.sqlite3`、`config.json`）。**严禁删除、污染、提交或在多 Worktree 间共享 `data/`**。

## 2. 多 Agent 分工（Orca 协作流）

1. **Gemini / Antigravity (`agy`，总控、前端负责与唯一 Git 管家)**
   - 与用户对齐需求、边界与验收标准。
   - 协调 Opus / Astra 起草并审定方案（写入当前工作树 `PLAN.md`）。
   - 负责**全部前端 UI、布局、CSS/Tailwind、动效与 UX 文案**。
   - 调度独立模型交叉审查 Diff、跑通测试与验收、用大白话向用户汇报，并**全权托管所有 Git 操作**。
2. **Claude（`Opus 5.5` / `claude-opus-5-5`，通过 `claude` CLI）**
   - 负责架构评审、复杂方案设计、跨模块红队审校、独立 Diff 审查与受控重构。
   - 除非用户明确要求，不负责前端视觉、样式与动效。
3. **Codex — Astra（`gpt-6.2-astra`，reasoning effort `high`，通过 `codex` CLI）**
   - 负责后端架构方案、状态机与接口契约设计、高风险改动红队评审与独立 Diff 审查（只读）。
4. **Codex — Sol（`gpt-6.2-sol`，reasoning effort `high`，通过 `codex` CLI）**
   - 负责按已确认的 `PLAN.md` 编写后端代码（`novel_forge/`）、纯逻辑模块、数据迁移脚本与回归测试（`tests/`），以及 Diff 红队审查与复杂 Bug 根因排查。
   - **严禁改动前端视觉、JSX 布局、CSS/Tailwind、动效与 UX 文案**；严禁越出任务指定的文件白名单。

## 3. Codex（Astra / Sol）执行规范

- **方案 / 只读审查任务（Astra 或 Sol 只读模式）**：只读分析代码，不修改文件，输出清晰的文件级改动计划、接口契约、边界风险与验证命令。
- **编码实现任务（Sol）**：
  - 严格遵循 `PLAN.md` 与总控给定的文件白名单及禁改清单；需求或契约有冲突时先向总控反馈，不擅自改产品方向。
  - 改动完成后必须运行对应的后端测试并汇报实际修改文件清单与测试结果。
  - **严禁自行执行 `git commit`、`git push`、`git reset --hard`** 或删除 `data/` 下的任何文件。
- 若通过 Orca 编排作为 Worker 启动（提示词包含 Task / Dispatch ID），遵守 Orca Worker 协议：遇阻时调用 `ask` 等待答复，完成后调用 `worker_done` 汇报可验证结果。

## 4. 交叉审 Diff 与 Git 全权托管约束

- **单一 Git 出口**：全仓库**仅总控 Gemini (`agy`) 允许执行 Git 写操作**；子 Agent（Claude / Codex）严禁执行任何 `git add`、`git commit`、`git push`、`git merge`、`git checkout`、`git reset` 等命令。
- **独立交叉审 Diff**：非琐碎改动完成后，由总控安排**未参与编写该部分代码的只读模型**做独立 Diff 审查（Sol 写后端 → Opus 审；Gemini 改前端/综合改动 → Astra 或 Sol 审），专门查逻辑漏洞、漏测、越权改动与误碰 `data/`；发现问题先修再报，最后由总控用大白话给用户汇报验收简报。
- **Git 分级安全锁**：
  - 当前 Worktree 分支查看状态/Diff 与验证通过后的局部提交，由总控执行（禁止 `git add -A` 或 `git add .`）。
  - **合并回 `main`、`git push` 推送远端、丢弃改动/回滚、删除分支**，必须先由总控用大白话列出改动文件清单与影响范围，**获用户明确确认后再执行**。
- 绝不提交 `/data/`、临时 `PLAN.md`（如需长期保留请归档到 `docs/`）、本地快捷方式（`*.lnk`）、临时脚本、打包 `.zip` 或任何密钥/令牌。
- 禁止使用 `--force`、改写已推送历史或修改非当前任务的远端分支。

## 5. 标准验证命令（Windows PowerShell）

- **后端测试**：
  ```powershell
  $env:NOVEL_FORGE_BACKGROUND_FEEDS = "0"
  .\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_*.py" -v
  ```
- **前端类型检查与构建**：
  ```powershell
  npm --prefix web-gemini run typecheck
  npm --prefix web-gemini run build
  ```
- **本地启动工作台**：
  ```powershell
  .\.venv\Scripts\python.exe -B -m novel_forge
  # 多 Worktree 并行预览时先指定空闲端口，例如：$env:PORT = "3458"
  ```
