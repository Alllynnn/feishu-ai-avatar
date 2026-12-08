# 系统架构深度拆解（Architecture）

> 本架构旨在把人从「飞书收消息 → 复制 → 贴给本地 Agent → 等结果 → 再复制回飞书」的低效搬运循环中彻底解放出来：**以飞书为统一入口，前台轻路由 15 秒分诊，后台多专职 Agent 独立代码仓并发闭环，人只在黄灯关键节点点一下“同意”。**

---

## 一、三层闭环总览

```mermaid
flowchart LR
    subgraph L1["1. 统一入口层（双引擎）"]
        FS["飞书工作群 / 私聊 / 话题 / 表情回复 / 机器人私聊"]
        LX["LarkAgentX\n(只收不回 WebSocket -> SQLite)"]
        LC["官方 lark-cli\n(Bot 卡片 / 群回复 / OpenAPI)"]
        FS --> LX
    end

    subgraph L2["2. 常驻守护 + 门控分流层（feishu_inbox_daemon.py）"]
        DM["多通道守护进程\n(LaunchAgent / systemd)"]
        DG["双层门控 decision_gate.py\nLayer1 0ms规则 + Layer2 LLM/多模态"]
        C3["3-Cursor 零丢漏合并状态机\n(queued / pushed / processed)"]
        LCG["三道 live_chat_guard\n真人开口零秒静音"]
        LX --> DM --> DG --> LCG --> C3
    end

    subgraph L3["3. 轻路由 + 多专职执行层"]
        WH["Webhook 唤醒\n(T3 Code / Claude Code / Codex / 自定义 HTTP)"]
        MR["前台轻路由总控\n(10-20s 分诊派发 · router_state.py)"]
        W1["专职 Agent A\n后端服务仓"]
        W2["专职 Agent B\n桌面端/客户端仓"]
        W3["专职 Agent C\nPMO / 进度中枢"]
        C3 --> WH --> MR
        MR --> W1
        MR --> W2
        MR --> W3
    end

    subgraph L4["4. 受保护直发层（feishu_reply.py）"]
        RP["feishu_reply.py\n话题防502 / 富文本&卡片 / 零秒live_chat_guard / 审计落账"]
        W1 --> RP
        W2 --> RP
        W3 --> RP
        RP --> LX
        RP --> LC
        LC --> FS
    end
```

---

## 二、核心机制拆解

### 1. 轻路由 · 重执行（治好单窗口越聊越傻）

- **单窗口反模式**：把所有飞书消息都塞进一个 Agent 对话里，10 轮之后上下文就会被无关截图、日志和不同项目的代码彻底污染，响应越来越慢、串台频发。
- **本框架解法**：
  - **前台总控（Master Router）**：保留全局轻量上下文，收到唤醒后仅运行 `router_state.py pull --lane main_inbox`，10～20 秒内判断归属项目与话题，直接派发给目标项目的专职对话，随后 `ack` 退出。**严禁在总控下载媒体或下场排障。**
  - **专职执行线程（Worker Threads）**：各自绑定真实业务代码仓，独立看图、查日志、改代码、跑测试、做只读复审，完成后**直接调用 `feishu_reply.py --execute` 回复原飞书会话/话题**（不回传总控排队），一次性查证线程发完即自动收尾。
  - **群话题自动绑定（`topic:*`），私聊绝不死绑**：群话题通过 `auto-bindings.json` 自动复用原执行线程；P2P 私聊结合 `recent_chat_context` 与 `dispatch-log.jsonl` 动态判断是旧事延续还是开启新话题，避免私聊串味。

### 2. 双层决策门控（`decision_gate.py`）

- **Layer 1（0ms 确定性规则）**：
  - 历史回填 >1 小时 → `IGNORE`
  - 机器人自身消息 → `IGNORE`（严格防自循环）
  - 系统通知（假勤/审批/账号安全中心/飞书团队等）→ `IGNORE`
  - 已绑定 VIP 专线 → `WAKE`
  - 飞书「当前版本不支持查看此消息」降级占位 → 先自动补拉原文，失败仍 `WAKE` 防误杀
  - 纯表情 / 活跃话题内纯致谢（「谢谢」「收到」「OK」）→ `IGNORE`
  - 明确 `@BotName`、`@主人 ai ...`、`ai ...`、AI/机器人活跃话题内追问 → `WAKE`
  - 表情回复（`reaction_watch`）：主人对机器人卡片贴 `OK`/`DONE` → 快捷审批 `WAKE`；同事在私聊或活跃话题对我方消息贴强信号表情 → `WAKE`；弱情绪表情（`LAUGH`/`HEART` 等）静默留库。
- **Layer 2（可选 LLM / 多模态门控）**：
  - 支持任意 OpenAI 兼容 `/chat/completions` 接口（如 `gpt-4o-mini`、`gemini-2.5-flash` 等），或支持原生多模态图片/语音/视频的 `/decisions` 端点。
  - **严格 Fail-Open**：超时、网络异常、未配 Key、文件超限或低置信度 `IGNORE` 一律安全放行，宁可多唤醒一次，绝不漏掉工作求助。

### 3. 三道 `live_chat_guard`（真人开口，AI 零秒闭嘴）

自动化最怕「主人本人正在群里或私聊里打字沟通，AI 却在几秒后突然插嘴」。本框架在 3 个时间点做硬拦截：
1. **入队拦截（`feishu_inbox_daemon.py`）**：准备入队唤醒前检查 `messages.db`，若主人刚在当前私聊/同话题发出人工消息，直接静默不唤醒。
2. **分诊拦截（`router_state.py pull`）**：每条事件附带 `owner_live_chat.blocked` 字段，总控看到 `true` 直接跳过不派发。
3. **发前零秒拦截（`feishu_reply.py` / `larkx_watch.py send`）**：即使执行线程已经查了 2 分钟正准备发出回复，发送前最后一毫秒再次只读扫描 `messages.db`；若主人已人工介入，**直接返回退出码 `2` 静默中止发送**（绝不覆写或打断真人对话）。

> **如何区分 AI 自己发的消息与主人人工发的消息？**
> 每次通过 `larkx_watch.py send` 发出的消息 `msg_id` 都会原子登记到 `ai_sent_msg_ids.txt`；同时识别机器人身份（`bot_identity`）与主人主动点名（`owner_ai_summon`），保证多轮 AI 话题不被误伤，真人接管立刻生效。

### 4. 3-Cursor 零丢漏合并状态机

突发消息（例如同事 5 秒内连续发 4 条消息 + 2 张截图）如果每条都打一次 Webhook，会导致 Agent 重复排队处理。
本守护进程对每条通道（`main_inbox` 及每个 `direct_webhook_routes`）维护 3 个游标：
- `latest_queued_id`：队列 JSONL 中最新已落盘的事件 ID
- `last_pushed_id`：上次发出 Webhook 唤醒时对应的最新事件 ID
- `last_processed_id`：Agent 完成路由调用 `router_state.py ack` 后确认的已处理游标

规则：
- 新消息先经过短防抖窗口（默认 4 秒）合并落盘到 JSONL；
- 当且仅当 `latest_queued_id > last_pushed_id` 且（上一批已处理完 `last_processed_id >= last_pushed_id` 或超过冷却兜底 `fallback_cooldown_secs`）时，才触发一次 Webhook 唤醒；
- Agent 处理完调用 `ack` 后，如果队列里又有新尾巴（`remaining_count > 0`），当场尾巡消化，彻底杜绝丢消息与重复唤醒。

### 5. 双引擎协作：`LarkAgentX` + 官方 `lark-cli`

| 能力维度 | `LarkAgentX`（个人号 WebSocket） | 官方 `lark-cli`（机器人 / OpenAPI） |
| --- | --- | --- |
| 实时收消息（全私聊 + 全群 + 话题 + 表情） | ✅ 个人号可见即收，跨租户可用 | ❌ 仅限机器人已入群且需企业审批事件订阅 |
| 个人号自然回复 + 原生 Markdown 富文本 | ✅ `richtext_md.py` 原生 POST 富文本 | ⚠️ 仅支持机器人身份或受限用户态 |
| 给主人发带**未读红点**的请示卡片 | ❌ 个人号自发自收无红点提醒 | ✅ `lark-cli --as bot --user-id <owner_open_id>` |
| 群内 `@Bot` Schema 2.0 彩色交互卡片 | ❌ | ✅ `feishu_reply.py --as auto` 自动切换卡片（失败自动降级 Markdown） |

> **安全铁律**：`LarkAgentX` 必须永远运行在**纯接收模式**（`LARKX_AGENT_BACKEND=none`、`LARKX_MARK_READ=false`，绝不加 `--agent`），只负责把消息同步到本地只读 SQLite `messages.db` 与下载媒体附件；一切决策与发送完全由本框架受控执行。

---

## 三、多 Agent 运行时接入方式

本框架通过**标准 JSON + HMAC-SHA256 签名 Webhook** 与本地 CLI 解耦，可无缝对接任意编码 Agent 生态：

### 方式 1：T3 Code（原生最佳实践）
1. 在 T3 Code 中为你的主总控线程创建一个 Webhook 触发的 Scheduled Task，将 Webhook URL 与 Secret 填入 `~/.config/feishu-ai-avatar/webhook.json`。
2. 在工作区放置 `AGENTS.md`（参考 `templates/AGENTS.template.md`）。
3. 守护进程收到飞书消息后触发 Webhook 唤醒总控；总控通过 `router_state.py pull` 拉取上下文，用 `router_state.py launch` 在对应代码仓拉起独立线程，或用 `t3_thread_send` 续投已有线程。

### 方式 2：Claude Code
- **单会话即时盯群**：直接安装 `skills/larkagentx-watch/SKILL.md`，用 Claude Code 的 `Monitor` 工具运行 `python3 scripts/larkx_watch.py watch --chat-id <id>` 实时监听特定会话。
- **全自动多通道守护**：起一个轻量本地 HTTP Webhook 接收器（监听 `127.0.0.1:8787`），收到 `feishu_inbox_daemon.py` 的 HMAC 签名推送后，调用 `claude -p "运行 router_state.py pull --lane main_inbox 并按 AGENTS.md 路由处理"`。

### 方式 3：Codex CLI / 任意自定义 Webhook Agent
- **无 `Monitor` 轮询模式**：在定时任务或循环中使用 `python3 scripts/larkx_watch.py watch --chat-id <id> --state-file /tmp/cursor.json --wait 60`（收到消息返回 0，超时返回 124）。
- **自定义 Webhook 桥接**：`feishu_inbox_daemon.py` 发送的标准 POST Payload 格式如下：
  ```json
  {
    "kind": "feishu_inbox_events",
    "lane": "main_inbox",
    "ts": "2026-12-08T10:00:00",
    "latest_queued_id": 1024,
    "latest_queued_reaction_id": 12,
    "pending_count": 2,
    "queue_file": "/Users/you/.config/feishu-ai-avatar/inbox-queue.jsonl",
    "processed_cursor_file": "/Users/you/.config/feishu-ai-avatar/processed_cursor.json"
  }
  ```
  HTTP Header 携带 `X-Webhook-Signature: sha256=<hmac_hex>`（使用 `webhook.json` 中的 `secret` 校验），你的任意 Agent 桥接服务验签后即可调用 `router_state.py pull` 和 `router_state.py ack` 完成闭环！
