# Codex 审查响应

Codex 独立审查见 `CODEX_REVIEW.md`。Muse 已处理其中可直接修复的问题：

- 控制台会话令牌不再传给 CLI 子进程环境；启动脚本使用 `umask 077`，日志和会话文件限制权限。
- 任务路径逐级拒绝 symlink；检查点不再对 Agent 可控 Git 配置执行 `git status/diff`，改用文件清单、大小和哈希作为 diff 证据。
- 额度接力只看终端错误通道和明确 quota/rate-limit 错误模式，普通结果中提及 rate limit 或 429 不触发切换。
- 任务执行增加进程内 claim，继续任务在状态事务内校验，避免并发重复运行；接力先保存检查点，再原子地只切换一次。
- Cookie 认证的 POST 必须带精确本地 Origin，并检查 Fetch Metadata；cookie 名包含端口。
- 额度解析校验标量类型；错误文本做凭据形状脱敏。
- 控制台关闭时终止已跟踪 CLI 进程组并 reconciling 任务状态；停止脚本严格匹配 `pixel-office/app.py`。
- 检查点记录正确的上一 Agent。

残余限制：

- 文件系统隔离依赖 Codex 默认沙箱、Claude 无工具交付模式、隔离工作目录和路径校验；本项目不声称提供额外的操作系统级 confinement，也不降低 CLI 默认保护。
- Cookie 仍是本机浏览器凭据；令牌每次启动轮换，服务只监听 127.0.0.1。不要分享带令牌 URL。
- Muse SSH 调度连接已在本次部署中真实验证；控制台直接激活仍未连接，页面和 README 均明确标记。
