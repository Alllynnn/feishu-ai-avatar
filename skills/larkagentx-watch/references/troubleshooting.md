# LarkAgentX Chat Watch — Reference & Troubleshooting

## Installation & `.env` expectations

Set `LARKX_DIR` in `~/.config/feishu-ai-avatar/.env` (or pass `--larkx-dir`):
- Repo: `~/LarkAgentX` (cloned from `https://github.com/cv-cat/LarkAgentX`)
- Data directory (`LARKX_HOME` in `<LARKX_DIR>/.env`): `<LARKX_DIR>/data`
  - `messages.db` — SQLite database written by `larkx.cli listen`; read-only for watchers.
  - `credentials.json` — Feishu web session cookie + `user_id` + `device_id`.
  - `listen.log` — detached daemon output created by `ensure-listener`.

Required safety flags in `<LARKX_DIR>/.env`:
```dotenv
LARKX_REGION=feishu
LARKX_AGENT_BACKEND=none
LARKX_MARK_READ=false
```

Why `larkx_watch.py` exists: invoking `.venv/bin/python -m larkx.cli` from outside `<LARKX_DIR>` raises `ModuleNotFoundError: No module named 'larkx'`, and `messages.db.create_time` is stored in **Unix seconds** (dividing by 1000 yields `1970-01-21`). The wrapper eliminates both pitfalls and parses `POST` rich-text inline images natively from protobuf.

## Auth expiration (`AUTH_EXPIRED`)

`ensure-listener` runs `LarkAuth.validate(fetch_profile=True)` before spawning the daemon. If Feishu web cookies have expired:
1. Do not loop or guess credentials.
2. Re-authenticate interactively in a terminal:
   ```bash
   cd "$LARKX_DIR"
   .venv/bin/python -m larkx.cli auth qr
   ```
   (Or `.venv/bin/python -m larkx.cli auth import --file <cookie_file>` if importing a web cookie; never paste raw cookies into command arguments.)
3. Re-run `python3 scripts/larkx_watch.py ensure-listener` once login succeeds.

## `larkx` vs official `lark-cli` backend choice

| Aspect | `larkx` (Personal Account) | Official `lark-cli` (Feishu Bot / OpenAPI) |
|---|---|---|
| Chat ID format | Numeric (`1000000000000000001`) — matches `messages.db` directly | Official `oc_...` / `ou_...` |
| Cross-tenant / external chats | Works for any chat visible in Feishu Web | Restricted to tenant/bot-joined chats |
| Bot interactive cards (Schema 2.0) | Native POST RichText (`richtext_md.py`) | Full Schema 2.0 Interactive Card (`feishu_reply.py --as bot`) |
| Unread badge on owner DM | Self-DM creates no unread badge | Bot DM (`--user-id <owner_open_id>`) produces real push notification + unread badge |
| Image / `POST` screenshot download | `download-media --msg-id <id>` handles both `IMAGE` and multi-image `POST` | Fallback via `lark-cli im +messages-resources-download` |

In this framework, `feishu_reply.py --as auto` combines **both**:
- Uses official `lark-cli --as bot` for owner-to-bot private approvals and group `@BotName` / bot-active topics (with Schema 2.0 cards + automatic Markdown fallback).
- Uses `larkx` personal-account mode for direct colleague P2P chats and normal group replies (with `richtext_md.py` native rich-text formatting and zero-second `live_chat_guard`).

## WebSocket reconnect gaps

`larkx.client.connect_websocket` sleeps briefly before reconnecting on transient drops; messages sent during those seconds may not be pushed via WS.
- `feishu_inbox_daemon.py` runs periodic `incremental_backfill` (`sync-active`) automatically.
- For immediate manual backfill on a specific chat:
  ```bash
  python3 scripts/larkx_watch.py recent --chat-id <chat_id> --sync --limit 10
  ```

## Running in Codex or non-`Monitor` environments

When a background monitor tool is unavailable (e.g., Codex CLI or cron heartbeats), persist the cursor in a state file so consecutive checks neither drop nor duplicate messages:

```bash
# Block up to 60s waiting for the next reply (exit 0 on message, 124 on timeout, 2 if listener died)
python3 scripts/larkx_watch.py watch --chat-id <chat_id> --state-file /tmp/larkx-cursor-<chat_id>.json --wait 60

# Or one-shot non-blocking poll inside a heartbeat/loop
python3 scripts/larkx_watch.py watch --chat-id <chat_id> --state-file /tmp/larkx-cursor-<chat_id>.json --once
```

## Resolving homonyms & new contacts

Feishu search commonly returns multiple accounts with the same display name or multiple groups with identical names.
1. Run `resolve "<name>"` first to inspect local `messages.db` chats (shows `latest_snippet` and `last_time`).
2. If not found locally, run `resolve "<name>" --remote`.
   - `type == "group"` → `id` is already the numeric `chat_id`.
   - `type == "user"` → `id` is `user_id`; run `resolve --open-p2p <user_id>` to get the numeric P2P `chat_id`.
3. Never guess between two candidates with the same display name; confirm with the user first.
