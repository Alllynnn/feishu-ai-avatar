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
