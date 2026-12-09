# 常见问题与排障指南（Troubleshooting）

> 遇到问题时，先运行一键体检命令：
> ```bash
> python3 scripts/setup.py --doctor
> ```

---

## 1. `AUTH_EXPIRED`：LarkAgentX 登录态过期

**症状**：日志出现 `AUTH_EXPIRED` 或 `ensure-listener` 返回 `"ok": false`。

**原因**：飞书 Web Session Cookie 过期或被异地登录顶下线。

**解决**：
```bash
cd "${LARKX_DIR:-$HOME/LarkAgentX}"
.venv/bin/python -m larkx.cli auth qr
# 扫码重新登录后验证：
python3 scripts/larkx_watch.py ensure-listener
```

> 严禁把原始 Cookie 粘贴进命令行参数或提交到 Git。

---

## 2. 群话题回复报 `502` 或未能进话题

**症状**：在话题群或子消息中回复时，飞书网关返回 `502 Bad Gateway`。

**原因**：飞书协议中对**已有话题内的子消息**同时传 `--root <root_id>` 和 `--quote <child_msg_id>` 会触发 502。

**解决**：
- 始终通过 `scripts/feishu_reply.py --chat-id <cid> --reply-to <msg_id> --text-stdin --execute` 发送，而不是手拼底层参数。
- `feishu_reply.py` 已内置防 502 策略：
  - 话题内子消息自动只传 `--root <root_id> --at <uid:name>`；
  - `force_topic_chat_ids` 主群新消息自动建话题；
  - 若网关偶发 502，自动降级为纯 `--quote` 重试一次。

---

## 3. `feishu_reply.py` 返回退出码 `2`（`live_chat_guard`）

**症状**：执行 `feishu_reply.py --execute` 返回 exit code `2`，JSON 显示 `"aborted": "live_chat_guard"`。

**说明**：**这是正常的安全保护，不是报错！** 表示系统检测到主人本人在过去 `window_secs`（默认 180 秒）内刚在同一私聊或同一话题里人工发过消息，AI 主动静默退场以避免打断真人聊天。

**处理**：
- 普通来信场景：直接保持静默并收尾，**不要重试**。
- 仅当明确属于主人主动点名（`owner_ai_summon`）时，才可显式传入 `--force-after-owner`。

---

## 4. 偶发漏消息（WebSocket 闪断）

**机制**：
- `feishu_inbox_daemon.py` 已内置 `incremental_backfill`（默认每 75 秒自动巡检最近活跃会话的 position 缺口并增量补齐）以及 `reaction_watch.fallback_poll`（默认每 90 秒补扫表情回复）。
- 如需手动立即补拉某会话最近消息：
  ```bash
  python3 scripts/larkx_watch.py recent --chat-id <chat_id> --sync --limit 10
  ```

---

## 5. 收到 `The current version doesn't support viewing this message.`

**原因**：部分新版飞书富文本/卡片消息在旧协议帧中会下发降级占位文本。

**处理**：
- 守护进程已内置自动 `refetch` 补拉真实正文；
- 若补拉仍失败，`decision_gate.py` Layer 1B-2 会跳过 LLM 门控直接 `WAKE` 并附带提示，避免误判为闲聊吞掉真实消息。

---

## 6. 群里 `@BotName` 没有走机器人卡片回复

请按以下顺序检查：
1. 运行 `lark-cli im +chat-list --as bot --format json` 确认机器人已拉入该群；
2. 检查 `~/.config/feishu-ai-avatar/config.json` 中的 `bot_identity.bot_name`、`bot_identity.mention_names`、`bot_identity.bot_numeric_id` 是否填写正确；
3. 如不想依赖群名反查，可在 `bot_identity.group_oc_chat_ids` 中显式配置 `"<numeric_chat_id>": "<oc_chat_id>"`；
4. 用 dry-run 验证路由决策（不真发）：
   ```bash
   python3 scripts/feishu_reply.py --chat-id <cid> --reply-to <mid> --text "dry run test"
   ```

---

## 7. macOS `LaunchAgent` 调试与重启

```bash
# 查看运行状态
launchctl print gui/$(id -u)/com.feishu-ai-avatar.daemon

# 查看实时日志
tail -f ~/Library/Logs/feishu-ai-avatar-daemon.log

# 修改配置或代码后重启守护进程
launchctl kickstart -k gui/$(id -u)/com.feishu-ai-avatar.daemon

# 停止并卸载
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.feishu-ai-avatar.daemon.plist
```

---

## 8. Windows 常见问题排查

### 8.1 终端中文乱码或 `UnicodeEncodeError`（GBK / CP936）

- 所有核心脚本已内置 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8` 与 `utf-8` 显式编码，但在交互式 PowerShell 窗口中手动排查时建议先执行：
  ```powershell
  chcp 65001
  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
  $env:PYTHONUTF8 = "1"
  $env:PYTHONIOENCODING = "utf-8"
  ```

### 8.2 Windows 任务计划程序（`FeishuAIAvatarDaemon`）状态查看与重启

```powershell
# 查看当前任务状态、上次运行时间与返回码
powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Status

# 立即手动重启任务
Stop-ScheduledTask -TaskName FeishuAIAvatarDaemon -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName FeishuAIAvatarDaemon

# 卸载任务
powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Uninstall
```

### 8.3 `pythonw.exe` 无黑窗运行时如何查看日志

- 通过 `deploy\register-windows-task.ps1 -Install` 注册的任务使用 `pythonw.exe` 运行（不会弹出黑色控制台窗口），守护进程会自动将全部标准输出与异常堆栈写入 UTF-8 日志文件：
  ```powershell
  Get-Content -Path "$env:USERPROFILE\.config\feishu-ai-avatar\daemon.log" -Encoding UTF8 -Wait -Tail 50
  ```
- 如需查看底层 `LarkAgentX` WebSocket 监听日志：
  ```powershell
  Get-Content -Path "$env:USERPROFILE\LarkAgentX\data\listen.log" -Encoding UTF8 -Wait -Tail 50
  ```

### 8.4 杀毒软件 / Windows Defender 拦截或文件替换偶发 `PermissionError`

- 状态文件落盘（`cursor.json`、`lane-push-state.json`、`auto-bindings.json`）已内置退避重试（`platform_compat.atomic_replace`），可自动消化杀毒实时扫描导致的瞬时占用。
- 若企业杀毒软件持续拦截 `pythonw.exe` 或 `LarkAgentX\.venv\Scripts\python.exe`：
  1. 将仓库目录与 `%USERPROFILE%\.config\feishu-ai-avatar\` 加入本地排除目录（需遵循公司 IT 安全策略）；
  2. 先在前台终端运行 `python scripts\setup.py --doctor` 与 `python scripts\feishu_inbox_daemon.py` 确认报错详情。
