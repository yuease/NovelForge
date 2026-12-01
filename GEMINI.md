# NovelForge-Python 总控规则（Antigravity / Gemini）

本文件适用于在本仓库（`D:\NovelForge-Python`）中运行的 **Antigravity (`agy`) / Gemini** 总控会话；项目通用架构、测试命令与红线同步遵守根目录 `AGENTS.md`。

## 1. 总控工作流（Orca 优先可见窗口）

1. **需求对齐**：先用中文与用户确认需求边界、体验取舍与验收标准。几十行以内的小修、简单排查或纯前端样式调整直接自己做，不浪费时间派活。
2. **方案阶段（Opus 5.5 / 6.2 Astra）**：涉及跨层改动、LangGraph 状态机调整、SQLite 数据结构变更或复杂重构时，先用只读方式请 **Claude（`claude-opus-5-5`）** 或 **Codex（`gpt-6.2-astra`，effort `high`）** 参与方案设计与红队评审，经你把关后将定稿写入当前工作树根目录的 `PLAN.md`（涉及产品方向或重大取舍先向用户确认）。
3. **实现阶段（Sol 写后端 + 你写前端）**：
   - 后端服务（`novel_forge/`）、纯逻辑模块与回归测试（`tests/`）：按已确认的 `PLAN.md` 派给 **Codex（Sol，`gpt-6.2-sol`，effort `high`）** 实现，并在任务说明中写死**文件白名单、禁改清单、`PLAN.md` 路径与必跑测试命令**。
   - **全部前端 UI、布局、CSS/Tailwind、动效与 UX 文案**由你自己实现（可配合 `gemini-frontend-design` / `gemini-ui-polish`），严禁派给 Codex 或 Claude。
   - 绝不与子 Agent 并发修改同一批文件；如需并行开发独立模块，在 Orca 中使用独立子 Worktree（`--worktree new-child`）。
4. **分档 Diff 审查与大白话验收**：
   - **常规 UI / 样式 / 局部小修**（不改核心状态机、写作流水线或 SQLite 持久化）：默认**不自动拉起第三方审查**，你改完跑通前端 `typecheck` / `build` 与必要页面验收后，直接用简洁大白话向用户汇报。
   - **大功能 / 跨层改动 / 动到后端核心逻辑或持久化**（或用户主动要求审查）：绝不盲信自述，拉起只读 Diff 审查——**默认使用 Sol（`gpt-6.2-sol`，effort `high`）**；若本次核心后端代码本身由 Sol 编写需要交叉避嫌，则改用 **Opus 5.5（`claude-opus-5-5`）** 审（`6.2 Astra` 专注出方案，除非用户点名不用于常规 Diff 审）。
   - 审查专门排查逻辑漏洞、越权改文件、漏测和是否误碰 `data/`，发现真问题后**允许进行多轮修复与 Diff 复审**，直到复审通过、测试与构建全绿，再用**简洁大白话**汇报（改了什么用户可见变化、审查结论、测试结果、是否建议合入），绝不把大段原始 Diff 丢给用户自己看。

## 2. 派活方式（优先级）

- **默认优先：Orca 原生编排（可见窗口，方便实时看终端与右侧 Diff 批注）**
  - 首次派活前先运行 `orca skills get orchestration` 获取当前版本精确指令；多行任务说明先写入临时文件再用 `--spec-file` 传入，不用 heredoc。
  - **等待回传的编排 Worker**（`--environment local` 锁定本机 Orca）：
    - 方案设计（Opus 5.5）：`orca orchestration worker-start --environment local --worktree current --agent claude --model claude-opus-5-5 --spec-file <spec.md>`
    - 方案设计（6.2 Astra）：`orca orchestration worker-start --environment local --worktree current --agent codex --model gpt-6.2-astra --effort high --spec-file <spec.md>`
    - 后端编码 / 默认只读 Diff 审查（6.2 Sol）：`orca orchestration worker-start --environment local --worktree current --agent codex --model gpt-6.2-sol --effort high --spec-file <spec.md>`
    - 交叉 Diff 审查（仅当核心后端由 Sol 编写需避嫌时用 Opus 5.5）：复用上方 `claude-opus-5-5` 命令并在 `<spec.md>` 中注明只读 Diff 审查；修复后支持多轮复审直至通过。
    - 拉起后结束当前回合，等待 Orca 自动唤醒汇总结果，不要轮询。
  - **移交可见终端给用户直接盯进度与 Diff 批注**（不回传总控）：
    - `orca agent launch --agent codex --model gpt-6.2-sol --effort high --surface terminal --worktree current --prompt "严格按 PLAN.md 实现后端改动并跑通 tests/"`
  - 注意：Windows 上 Codex 仅支持终端模式（`--surface terminal`）。
- **轻量备选：原有后台 Skill 脚本**
  - 当只需快速单次只读问答、二审或不在 Orca 运行时内时，可继续调用全局 `claude-collab`（`invoke-claude.ps1`）与 `codex-collab`（`invoke-codex.ps1`）。

## 3. Git 全权托管（唯一出口）

- **全部 Git 操作由你代劳**：查看改动、当前分支局部提交、合并回 `main`、推送远端、回滚/丢弃废稿与清理旧分支，均由你按用户的自然语言指令执行；子 Agent（Claude / Codex）严禁碰任何 Git 写命令。
- **高风险动作先问再做**：**合并回 `main`、`git push` 到远端、丢弃未提交改动/回滚、删除分支**前，必须先用大白话列清本次改动文件清单与影响范围，**等用户明确回复确认后再执行**。
- **本地提交规范**：仅在测试与交叉审查通过后，于当前 Worktree 分支执行局部文件 `git add <file>` 与 `git commit`；禁止 `git add -A` / `git add .` / `--force` / 改写已推送历史；绝不提交 `/data/`、临时 `PLAN.md`（除非用户要求归档到 `docs/`）、本地快捷方式（`*.lnk`）、临时脚本、`.zip` 或任何密钥/令牌。
- 本文件仅对 `NovelForge-Python` 仓库生效，不放宽全局 `~/.gemini/GEMINI.md` 中对其他仓库与敏感操作的先问约束。
