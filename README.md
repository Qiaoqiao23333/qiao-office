# Pixel Office 本地 AI 控制台

Pixel Office 是一个只在本机运行的 AI 团队控制台：

- **Muse**：项目经理 / 调度
- **Claude Code**：设计与实现工程师
- **Codex**：独立测试、代码审查，必要时并行实现

页面包含三人的像素工位、暖色复古办公室、绿植、咖啡区和黄嘴套橘白猫访客；统一任务输入、自动/Claude/Codex/Muse 选择、任务卡片、实时状态、停止/继续、结果、额度与重置时间。

## 启动与停止

在 Mac 的 `museworker` 账户终端中：

```bash
cd ~/workspace/pixel-office
./start.sh
```

启动脚本只监听 `127.0.0.1:18765`，并输出带高强度本地会话令牌的 URL。把完整 URL 粘贴到本机浏览器打开；首次打开后令牌会写入 `HttpOnly; SameSite=Strict` cookie 并跳转到无令牌 URL。不要分享该 URL。

停止：

```bash
cd ~/workspace/pixel-office
./stop.sh
```

前台启动（调试或后台进程无法持久时）：

```bash
cd ~/workspace/pixel-office
python3 app.py --port 18765
```

前台模式会打印带令牌 URL，按 `Ctrl+C` 停止。本项目不修改系统启动项；Mac 重启、注销或进程被终止后需要重新运行启动命令。可用 `PIXEL_OFFICE_PORT=18766 ./start.sh` 换一个本机端口。

## 安全边界

- 只绑定 `127.0.0.1`，不暴露给 Tailscale、局域网或公网。
- 每次启动生成随机高强度会话令牌；无认证请求返回 401。
- 严格检查 `Host: 127.0.0.1:<port>`，防 DNS rebinding。
- POST 检查 Origin/Referer，并要求自定义 `X-Pixel-Office: 1` 请求头防 CSRF。
- 每个任务使用 `tasks/<task-id>/workspace/` 新建隔离目录，并初始化本地空 Git 仓库（无远程操作）。
- CLI 使用 argv 数组调用，不经过 shell；不使用 sudo、API key、跳过沙箱/审批或完全访问参数。
- 程序不会自动确认安全权限。真实 CLI 因登录、权限、审批、网络或安全警告失败时，任务会停在失败状态并显示真实原因类别。
- 路径处理拒绝 symlink 写入；工作区清单不跟随 symlink。
- 只记录非敏感任务状态、输出和额度白名单字段；不读取个人账户或认证文件。

## 任务执行方式

创建任务必须勾选手动确认。自动选择规则：包含审查/测试/检查/review/test/audit 的任务交给 Codex，其他任务交给 Claude Code。

- **Claude Code**：通过 `~/.local/bin/claude -p --output-format stream-json --verbose` 执行。提示要求 Claude 不使用工具、直接返回完整交付物，控制台把最终回复保存到任务工作区的 `result.md`。这样不绕过 Claude 的工具审批。若 stream-json 真实返回 `rate_limit_info`，只保存状态、类型、重置时间和百分比等白名单字段。
- **Codex**：通过官方 Codex CLI `exec --sandbox workspace-write --output-last-message final_message.md` 在隔离工作区执行。本机 Codex exec 默认是只读沙箱，因此显式选择正常的 workspace-write 沙箱以便在隔离任务目录内写文件；审批策略保持 CLI 默认；越界升级不会被程序自动确认，不使用完全访问或跳过审批参数。最终回复保存在 `final_message.md`，任务文件留在同一工作区。
- **Muse**：控制台内直接激活 Muse 的桥接未连接，页面会明确标记。分配给 Muse 的任务进入 `waiting_muse`，由 Muse 通过现有 Muse 聊天和已授权 SSH 使用 `muse_bridge.py` 领取、提交结果。共享状态文件是 `data/state.json`。

Muse 桥接命令（由 Muse 经已授权 SSH 在本目录运行）：

```bash
python3 muse_bridge.py list
python3 muse_bridge.py show <task-id>
python3 muse_bridge.py submit "任务内容" --acceptance "验收标准"
python3 muse_bridge.py claim <task-id>
python3 muse_bridge.py complete <task-id> --result "真实结果"
python3 muse_bridge.py fail <task-id> --error "真实失败原因"
```

若要让控制台按钮直接激活 Muse，需要官方接口或用户配对确认；在没有这些条件前，本项目不声称已实现直接激活，也不安装 Gadget SDK、不读取 Muse 内部 API、cookie 或浏览器缓存。

## 额度

- **Codex**：点击“刷新 Codex 额度”后，通过官方 app-server JSON-RPC `account/rateLimits/read` 读取。只保存 `limitId/limitName`、窗口 `usedPercent`、剩余百分比、`windowDurationMins`、`resetsAt`、达到限制类型和可用重置次数等白名单字段；不保存账户隐私或重置 credit id。不会自动消费重置额度。
- **Claude Code**：没有在本项目中伪造自动查询。真实任务的 stream-json 若返回 `rate_limit_info`，页面显示该真实数据；否则显示未知，可按官方界面数值手动更新使用百分比和重置时间。
- **Muse**：Muse 是 muse.ai 个人代理而非 Muse Code；未经验证没有可用官方聊天额度 API。页面只支持手动记录，不做自动推测。

## 额度接力

只有明确的 quota / rate limit / 429 / 使用额度耗尽错误才会触发自动接力。普通错误、未登录、权限、审批、网络或安全警告不会自动切换。

接力时程序会：

1. 停止当前 Agent 的本次执行；
2. 保存 `tasks/<task-id>/checkpoint.json` 和 `handoff.md`，包含原始目标、过程事件、验收标准、工作区文件清单、Git 状态/diff、待办、已有结果和错误；
3. 在同一个隔离工作区让备用 Agent 继续；
4. 最多自动切换一次，避免两个 Agent 同时修改同一文件；
5. 备用 Agent 也无额度时进入 `paused_quota`，不自动购买或重置额度。

页面上的“模拟额度耗尽接力测试（不调用真实 CLI）”会创建带 TEST 标记的任务，用注入的模拟 quota 错误验证接力逻辑，不消耗订阅额度。不要为了测试真的耗尽额度。

## 验收测试

```bash
cd ~/workspace/pixel-office
python3 -B -m unittest -v tests.test_pixel_office
```

测试覆盖：手动确认、模拟接力只切换一次、普通审批错误不切换、备用额度耗尽暂停、Codex/Claude 额度白名单解析、symlink 不跟随、HTTP 未认证/坏 Host/跨源/缺 CSRF 头拒绝、API 模拟任务、Muse 桥接提交/领取/完成。

服务器启动后，可从用户入口运行：

```bash
python3 -B tests/manual_entry_test.py
```

默认入口测试不调用真实模型任务，但会刷新 Codex 额度并创建模拟/Muse 桥接测试任务。`--real` 会额外运行一个极小 Claude 任务和一个极小 Codex 任务，会消耗少量订阅额度。

## 文件结构

```text
pixel-office/
  app.py                  # Python 标准库后端
  muse_bridge.py          # Muse SSH 桥接 CLI
  static/index.html       # 像素办公室前端（无外部依赖）
  tests/test_pixel_office.py
  start.sh / stop.sh
  data/state.json         # 共享任务与额度状态（运行后生成）
  tasks/<id>/workspace/   # 每个任务的隔离工作区
  runtime/                # pid、日志和本地会话 URL（运行后生成）
```

## 已知限制

- Claude 任务以最终回复交付物为主，不直接使用 Claude 工具改文件；需要多文件代码时，请要求 Claude 在回复中给出完整代码，或把实现/审查任务交给 Codex 在隔离工作区完成。
- Codex 的实际可写范围取决于其默认沙箱和本机配置；若审批受阻，任务会如实失败，不会降低安全保护。
- 额度百分比和重置时间只有在官方接口真实返回或用户手动更新后才显示；未知就是未知。

## English simplified UI

The console UI is in English and uses a single-screen client-style layout: office scene on the left, New task / quota / Recent tasks on the right, and secondary controls under More. The previous frontend is kept as `frontend-v1.html.bak`. Codex's simplified-UI review is in `CODEX_REVIEW_V2.md`.

## 2.5D isometric office

The frontend is a top-down 2.5D isometric 16-bit pixel office with three workstations, a glass meeting room, coffee area, city windows, and a roaming orange-and-white cat. Character position/action is derived only from real backend agent/task state; unknown quota remains Unknown. Click a nameplate to inspect tasks, logs, quota/reset, and relay records. The operations panel can be collapsed. Codex review: `CODEX_REVIEW_ISO.md`.

## In-office task board

The office scene includes a clickable TASK BOARD showing the live count and first ongoing tasks. Clicking it zoom-ins to a full board listing all ongoing tasks grouped by status, with expandable details and stop actions. Unknown or stale state is labeled instead of showing fabricated tasks.

## Claude quota

Use Refresh beside Claude Code in the quota panel. Pixel Office runs the official `claude -p /usage` command locally, parses only the five-hour and seven-day used percentages and reset times, and displays the limiting remaining percentage plus both windows. Stale data is labeled and shown as Unknown after 15 minutes.

## Muse wake-up and usage

Muse checks Pixel Office through the authorized SSH bridge about every 30 seconds. Submitting a Muse task in the console wakes Muse automatically to claim and execute it; no chat prompt is needed. Muse subscription usage is synced by Muse into the quota panel when it wakes and about every 6 hours.

## Multimodal task input

New tasks accept text plus up to 5 attachments (5 MB each, 10 MB total): file picker, drag-and-drop, paste, images, audio files, and in-browser voice recording. Voice audio is saved with the task; browser speech recognition adds a transcript to the text box when available. Attachments are stored under the isolated task workspace `attachments/` directory, shown in task details, and downloadable through the authenticated local console. Claude can inspect small text attachments inline; use Muse or Codex for images, audio, and larger files.

## Task board sync with qiao-office Space (option C)

The Muse Space **qiao-office** and this local console show the same task board.
Muse is the bridge (verified SSH, `museworker` only); neither side exposes a port.

- `python3 muse_bridge.py sync-export [--recent 20]` prints local-origin tasks
  (all active + most recent 20 terminal) plus a `space_mirrors` index as JSON.
- `python3 muse_bridge.py sync-import` reads Space tasks JSON from stdin and
  upserts read-only mirrors (`origin: "space"`, `origin_id: "space:<id>"`).
- Stable origin IDs: local tasks are `local:<id>`, Space tasks are `space:<id>`.
  Re-sync is idempotent: no duplicates, events merged/deduped by time+message,
  newer `updatedAt` wins for status/result.
- Status mapping Space→local: pending→queued, running→running,
  waiting_approval→waiting_approval, completed→completed, failed→failed,
  cancelled→stopped. Local→Space: queued/waiting_muse→pending, running→running,
  waiting_approval/paused_quota→waiting_approval, stopped→cancelled,
  failed→failed, completed→completed.
- Mirrors are never executed: they never enter `waiting_muse`, Stop/Continue and
  bridge claim refuse them, shutdown reconcile skips them, and they do not drive
  agent status. The UI shows LOCAL/SPACE badges.
- `waiting_approval` means a decision is needed; reply in the main Muse chat.

## Changelog

### 2026-12-28

Local console (this repo): board sync with the Space, black input text on warm
wood panels. 14 unittests pass.

Muse Space **qiao-office** (source not in this repo — it lives in Muse):
repo/project shared tables finalized as small square isometric tables
(1.15×1.15), true 2:1 iso chairs facing center, seat below tabletop, small
edge labels; Results / 成果验收 view (delivery status vs review verdict kept
separate, PASS/FAIL/UNVERIFIED badges, real deliverable previews); projects
Oji, qiao-office, and 德国求职 / DE Job Search; simplified minimal-text UI.
Space data (tasks, quota, results) is not published here.
