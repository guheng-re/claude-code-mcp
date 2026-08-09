# Claude Code（代码智能体）MCP（模型上下文协议）

该服务提供 `run_claude` 工具，接收 `prompt` 与 `cwd` 两个必填参数。

服务在每个工作目录首次成功执行后保存 Claude Code（克劳德代码代理）会话编号；同一工作目录的后续调用自动恢复该会话。会话映射保存在 `claude_state/sessions.json`，日志保存在 `claude_logs`。

Claude Code（克劳德代码代理）会在上下文接近上限时自动压缩。若恢复的旧会话已无法压缩且触发上下文长度错误，服务会自动创建新会话、更新该工作目录映射，并仅重试当前任务一次；首次失败的日志路径会随结果一并返回。

服务使用当前 Claude Code（代码智能体）的默认模型配置，并以 JSON（数据格式）返回 `summary`、`changed_files`、`tests` 与 `blockers`。在 Codex（代码智能体）全局配置中将入口设置为 `claude_code_mcp.py` 后，重启 Codex（代码智能体）。
