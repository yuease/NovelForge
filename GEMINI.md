## NovelForge 项目特有约束

- 本仓库（`d:\NovelForge-Python`）完成改动并通过测试、构建与必要实机验收后，自动执行局部文件 `git add`、`git commit` 与 `git push origin main`，无需再次询问。
- 提交前必须明确列出本次改动文件，禁止使用 `git add -A` 或 `git add .`；绝不提交 `/data/`、本地快捷方式、临时脚本或任何密钥/令牌。
- 禁止使用 `--force`、改写已推送历史或修改非 `main` 远端分支。
- 本文件仅对 NovelForge 仓库生效，不放宽全局 `~/.gemini/GEMINI.md` 中对其他仓库与敏感操作的先问约束。
