#!/usr/bin/env python3
"""Unified safe Feishu reply wrapper for all T3 worker threads, PMO, and daemon instant-ACK.

Programmatically enforces all workspace Feishu reply guardrails so worker threads can reply
directly without bouncing back through the master inbox thread:
1. Auto-loads `config.json` (`force_topic_chat_ids`, `dispatch_log_file`).
2. Inspects local `messages.db` (read-only) for `--reply-to <msg_id>` to resolve `root_id`,
   `sender_id`, `sender_name`, `chat_type`, `position`, and `scope`:
   - For `force_topic_chat_ids` or messages already inside a topic:
     * If `root_id` exists and `root_id != reply_to`: sends with `--root <root_id> --at <uid:name>`
       (NEVER passes `--quote <child_msg_id>` which triggers Feishu gateway 502).
     * If `root_id` is empty: starts a topic on that message via `--root <reply_to> --quote <reply_to>`.
     * Built-in automatic 502 fallback: retries once with pure `--quote <reply_to>` (no `--root`).
   - For normal group main-stream messages: passes `--quote <reply_to>` (auto quote + @mention).
   - For P2P messages: passes `--quote <reply_to>` when `--reply-to` is given.
3. Auto-enforces rich-text Markdown (`--format rich`) for structured/long messages or when `--title` is set.
4. Preserves `larkx_watch.py send`'s zero-second `live_chat_guard` (exit code 2 on human live chat).
5. Atomically appends an audit record to `feishu-dispatch-log.jsonl` (locked via `fcntl.flock`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import avatar_paths  # noqa: E402
import decision_gate  # noqa: E402
import larkx_watch  # noqa: E402
import platform_compat  # noqa: E402
import richtext_md  # noqa: E402

LARKX_WATCH_PY = SCRIPT_DIR / "larkx_watch.py"
DEFAULT_CONFIG_PATH = avatar_paths.get_config_path()
DEFAULT_DISPATCH_LOG = avatar_paths.get_dispatch_log_path()
DEFAULT_STATE_DIR = avatar_paths.get_state_dir()
DEFAULT_BOT_CHATS_CACHE = DEFAULT_STATE_DIR / "bot-chats-cache.json"
DEFAULT_OM_ID_CACHE = DEFAULT_STATE_DIR / "om-id-cache.json"
BOT_CHATS_CACHE_TTL_SECS = 600
DEFAULT_OWNER_BOT_DM_CHAT_IDS: Set[str] = set()
DEFAULT_OWNER_OPEN_ID = ""
DEFAULT_OWNER_BOT_NAME = "AvatarBot"


def _load_config(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _lookup_message(db_path: Path, msg_id: str) -> Optional[Dict[str, Any]]:
    if not msg_id or not db_path.is_file():
        return None
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            """
            SELECT id, msg_id, chat_id, chat_name, chat_type, scope, position,
                   root_id, parent_id, anchor, sender_id, sender_name, direction,
                   create_time, content
            FROM messages
            WHERE msg_id = ?
            LIMIT 1
            """,
            (str(msg_id),),
        ).fetchone()
        return dict(row) if row is not None else None
    except Exception:
        return None
    finally:
        con.close()


def _lookup_chat_meta(db_path: Path, chat_id: str) -> Tuple[int, str]:
    if not chat_id or not db_path.is_file():
        return 0, ""
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            """
            SELECT chat_type, chat_name
            FROM messages
            WHERE chat_id = ? AND chat_type > 0
            ORDER BY id DESC
            LIMIT 1
            """,
            (str(chat_id),),
        ).fetchone()
        if row is not None:
            return int(row["chat_type"] or 0), str(row["chat_name"] or "")
        return 0, ""
    except Exception:
        return 0, ""
    finally:
        con.close()


def _get_force_topic_chat_ids(cfg_data: Dict[str, Any]) -> Set[str]:
    """Return all chat_ids that must always reply in thread (force_topic_chat_ids + bot_group_routes with reply_in_thread)."""
    perms = cfg_data.get("permissions") or {}
    threading_policy = perms.get("reply_threading_policy") or {}
    ids: Set[str] = {str(x).strip() for x in (threading_policy.get("force_topic_chat_ids") or []) if str(x).strip()}
    for route in (cfg_data.get("bot_group_routes") or []):
        if not isinstance(route, dict) or not route.get("enabled", True):
            continue
        if route.get("reply_in_thread"):
            cid = str(route.get("chat_id") or "").strip()
            if cid:
                ids.add(cid)
    return ids


def _resolve_threading(
    cfg_data: Dict[str, Any],
    db_path: Path,
    my_uid: str,
    chat_id: str,
    reply_to: Optional[str],
    explicit_root: Optional[str],
    explicit_quote: Optional[str],
    explicit_at: List[str],
) -> Dict[str, Any]:
    """Compute safe (--root, --quote, --at, chat_name, chat_type, mode_reason)."""
    force_topic_ids = _get_force_topic_chat_ids(cfg_data)

    msg_meta = _lookup_message(db_path, reply_to or explicit_quote or "") if (reply_to or explicit_quote) else None
    chat_type = int((msg_meta or {}).get("chat_type") or 0)
    chat_name = str((msg_meta or {}).get("chat_name") or "")
    if chat_type == 0 or not chat_name:
        ct_db, cn_db = _lookup_chat_meta(db_path, chat_id)
        if chat_type == 0:
            chat_type = ct_db
        if not chat_name:
            chat_name = cn_db

    is_group = chat_type in (2, 3) or (chat_id in force_topic_ids)
    at_list = list(explicit_at or [])

    # Respect explicit --root if caller already resolved it, but strip child --quote to prevent 502
    if explicit_root:
        eff_root = str(explicit_root).strip()
        eff_quote = str(explicit_quote).strip() if explicit_quote else None
        if eff_quote and eff_quote != eff_root:
            eff_quote = None
        if is_group and not at_list and msg_meta:
            sid = str(msg_meta.get("sender_id") or "").strip()
            sname = str(msg_meta.get("sender_name") or "").strip()
            if sid and sid != my_uid:
                at_list.append(f"{sid}:{sname}" if sname else sid)
        return {
            "root": eff_root,
            "quote": eff_quote,
            "at": at_list,
            "chat_type": chat_type,
            "chat_name": chat_name,
            "mode": "explicit_topic",
        }

    target_mid = str(reply_to or explicit_quote or "").strip()
    if not target_mid:
        return {
            "root": None,
            "quote": None,
            "at": at_list,
            "chat_type": chat_type,
            "chat_name": chat_name,
            "mode": "direct_message",
        }

    db_root = str((msg_meta or {}).get("root_id") or "").strip()
    db_anchor = str((msg_meta or {}).get("anchor") or "").strip()
    db_scope = str((msg_meta or {}).get("scope") or "").strip().lower()
    db_pos = int((msg_meta or {}).get("position") or 0)
    sender_id = str((msg_meta or {}).get("sender_id") or "").strip()
    sender_name = str((msg_meta or {}).get("sender_name") or "").strip()

    in_existing_topic = bool(
        is_group
        and (
            (db_root and db_root != target_mid)
            or db_scope == "topic"
            or db_pos == -3
            or (db_anchor and db_anchor != target_mid)
        )
    )
    force_topic = chat_id in force_topic_ids

    if is_group and (in_existing_topic or force_topic):
        topic_root = db_root or db_anchor or target_mid
        if topic_root != target_mid:
            # Replying inside an existing topic: pass --root + --at ONLY (never child --quote -> 502)
            if not at_list and sender_id and sender_id != my_uid:
                at_list.append(f"{sender_id}:{sender_name}" if sender_name else sender_id)
            return {
                "root": topic_root,
                "quote": None,
                "at": at_list,
                "chat_type": chat_type,
                "chat_name": chat_name,
                "mode": "existing_topic_reply",
            }
        # Message is in main group stream of a force_topic chat -> create topic on it
        return {
            "root": target_mid,
            "quote": target_mid,
            "at": at_list,
            "chat_type": chat_type,
            "chat_name": chat_name,
            "mode": "create_topic_reply",
        }

    # Normal group main stream or P2P -> pure --quote (larkx_watch auto-adds @mention in groups)
    return {
        "root": None,
        "quote": target_mid,
        "at": at_list,
        "chat_type": chat_type,
        "chat_name": chat_name,
        "mode": "group_quote_reply" if is_group else "p2p_quote_reply",
    }


def _read_text(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if args.text_file:
        return Path(args.text_file).expanduser().read_text(encoding="utf-8")
    if args.text_stdin:
        return sys.stdin.read()
    raise SystemExit("Error: provide one of --text, --text-file, or --text-stdin.")


def _choose_format(req_format: str, text: str, title: Optional[str]) -> str:
    if req_format in ("rich", "plain"):
        return req_format
    if title or len(text) > 120 or richtext_md.has_rich_markdown(text, title):
        return "rich"
    return "plain"


def _get_live_guard_policy(cfg_data: Dict[str, Any]) -> Dict[str, Any]:
    perms = cfg_data.get("permissions") if isinstance(cfg_data, dict) else None
    lcg = (perms or {}).get("live_chat_guard") if isinstance(perms, dict) else None
    lcg = lcg if isinstance(lcg, dict) else {}
    return {
        "enabled": bool(lcg.get("enabled", True)),
        "window_secs": int(lcg.get("window_secs") or 180),
        "only_block_after_message": bool(lcg.get("only_block_after_message", True)),
    }


def _build_send_cmd(
    chat_id: str,
    root: Optional[str],
    quote: Optional[str],
    at_list: List[str],
    fmt: str,
    title: Optional[str],
    force_after_owner: bool,
    live_guard_secs: int,
    execute: bool,
    no_auto_at: bool,
    guard_reply_to: Optional[str] = None,
    only_block_after_message: bool = True,
    guard_after_ts: Optional[float] = None,
) -> List[str]:
    cmd = [
        sys.executable,
        str(LARKX_WATCH_PY),
        "send",
        "--chat-id",
        str(chat_id),
        "--text-stdin",
        "--format",
        fmt,
        "--live-guard-secs",
        str(live_guard_secs),
    ]
    if title:
        cmd.extend(["--title", title])
    if root:
        cmd.extend(["--root", str(root)])
    if quote:
        cmd.extend(["--quote", str(quote)])
    if guard_reply_to:
        cmd.extend(["--guard-reply-to", str(guard_reply_to)])
    if guard_after_ts is not None and float(guard_after_ts) > 0.0:
        cmd.extend(["--guard-after-ts", str(guard_after_ts)])
    if not only_block_after_message:
        cmd.append("--guard-any-recent")
    for item in at_list:
        cmd.extend(["--at", str(item)])
    if no_auto_at:
        cmd.append("--no-auto-at")
    if force_after_owner:
        cmd.append("--force-after-owner")
    if execute:
        cmd.append("--execute")
    return cmd


def _append_dispatch_log(log_path: Path, record: Dict[str, Any]) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            with platform_compat.file_lock(f, exclusive=True):
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
    except Exception as e:
        print(f"WARN failed writing dispatch log {log_path}: {e}", file=sys.stderr)


def _resolve_owner_bot_dm(cfg_data: Dict[str, Any], chat_id: str) -> Optional[Dict[str, str]]:
    """Return bot-DM config if `chat_id` is the owner's private chat with the Feishu bot.

    Sending to that chat via user-mode `larkx` posts as `dir=out, sender=我` (owner messaging
    himself with no unread notification). Routing via `lark-cli --as bot --user-id <owner_open_id>`
    delivers a real bot push with unread badge.
    """
    cid = str(chat_id or "").strip()
    dm_cfg = cfg_data.get("owner_bot_dm") if isinstance(cfg_data, dict) else None
    dm_chat_ids: Set[str] = set(DEFAULT_OWNER_BOT_DM_CHAT_IDS)
    owner_open_id = DEFAULT_OWNER_OPEN_ID
    bot_name = DEFAULT_OWNER_BOT_NAME
    if isinstance(dm_cfg, dict):
        for x in (dm_cfg.get("chat_ids") or []):
            if str(x).strip():
                dm_chat_ids.add(str(x).strip())
        if str(dm_cfg.get("owner_open_id") or "").strip():
            owner_open_id = str(dm_cfg["owner_open_id"]).strip()
        if str(dm_cfg.get("bot_name") or "").strip():
            bot_name = str(dm_cfg["bot_name"]).strip()
    if not owner_open_id and isinstance(cfg_data, dict):
        for br in (cfg_data.get("bot_group_routes") or []):
            if isinstance(br, dict) and str(br.get("owner_open_id") or "").strip():
                owner_open_id = str(br["owner_open_id"]).strip()
                break
    if cid in dm_chat_ids and owner_open_id:
        return {"chat_id": cid, "owner_open_id": owner_open_id, "bot_name": bot_name}
    return None


def _find_lark_cli() -> str:
    return platform_compat.find_lark_cli() or "lark-cli"


_CARD_AT_USER_ID_RE = re.compile(r'<at\s+user_id="([^"]+)">[^<]*</at>')


def _pick_card_template(title: str) -> str:
    t = title or ""
    if any(k in t for k in ("告警", "失败", "报错", "异常", "受阻", "阻塞", "风险", "超时", "故障")):
        return "orange"
    if any(k in t for k in ("完成", "已上线", "已发布", "成功", "已解决", "已通过", "验收")):
        return "green"
    return "blue"


def _build_bot_card_json(text: str, title: Optional[str]) -> str:
    card_md = _CARD_AT_USER_ID_RE.sub(r"<at id=\1></at>", text or "")
    card: Dict[str, Any] = {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": card_md,
                }
            ]
        },
    }
    clean_title = (title or "").strip()
    if clean_title:
        card["header"] = {
            "title": {
                "tag": "plain_text",
                "content": clean_title,
            },
            "template": _pick_card_template(clean_title),
        }
    return json.dumps(card, ensure_ascii=False)


def _should_use_bot_card(
    text: str,
    title: Optional[str],
    args: argparse.Namespace,
    *,
    is_group: bool = False,
    default_group_card: bool = True,
) -> bool:
    if args.format == "plain":
        return False
    if args.kind == "instant_ack" and not (title and title.strip()):
        return False
    if args.format == "rich":
        return True
    if is_group and default_group_card:
        return True
    return bool((title and title.strip()) or len(text) > 120 or richtext_md.has_rich_markdown(text, title))


def _send_owner_bot_dm(
    bot_dm: Dict[str, str],
    text: str,
    title: Optional[str],
    args: argparse.Namespace,
    cfg_data: Dict[str, Any],
) -> int:
    """Deliver a real Feishu bot DM to the owner via `lark-cli im +messages-send --as bot`."""
    use_card = _should_use_bot_card(text, title, args, is_group=False)
    lark_cli = _find_lark_cli()

    if use_card:
        payload = _build_bot_card_json(text, title)
        fmt_name = "bot_card"
        cmd = [
            lark_cli,
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--user-id",
            bot_dm["owner_open_id"],
            "--msg-type",
            "interactive",
            "--content",
            "-",
            "--format",
            "json",
        ]
    else:
        payload = text
        if title and title.strip() and not payload.lstrip().startswith("#"):
            payload = f"### {title.strip()}\n\n{payload}"
        fmt_name = "bot_markdown"
        cmd = [
            lark_cli,
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--user-id",
            bot_dm["owner_open_id"],
            "--markdown",
            "-",
            "--format",
            "json",
        ]

    if not args.execute:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "mode": "owner_bot_dm",
                    "format": fmt_name,
                    "chat_id": bot_dm["chat_id"],
                    "chat_name": bot_dm["bot_name"],
                    "owner_open_id": bot_dm["owner_open_id"],
                    "cmd": cmd,
                    "preview": payload[:400],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    proc = subprocess.run(
        cmd,
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=platform_compat.utf8_env(),
        timeout=40,
        **platform_compat.subprocess_hidden_kwargs(),
    )
    # Fallback to --markdown if interactive card fails (e.g. unsupported syntax or size limit)
    if proc.returncode != 0 and use_card:
        fb_md = text
        if title and title.strip() and not fb_md.lstrip().startswith("#"):
            fb_md = f"### {title.strip()}\n\n{fb_md}"
        fb_cmd = [
            lark_cli,
            "im",
            "+messages-send",
            "--as",
            "bot",
            "--user-id",
            bot_dm["owner_open_id"],
            "--markdown",
            "-",
            "--format",
            "json",
        ]
        proc = subprocess.run(
            fb_cmd,
            input=fb_md,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=40,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        fmt_name = "bot_markdown_fallback"

    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        if raw_out:
            print(raw_out)
        if raw_err:
            print(raw_err, file=sys.stderr)
        return proc.returncode

    sent_msg_id = ""
    try:
        parsed = json.loads(raw_out)
        data = parsed.get("data") if isinstance(parsed, dict) else {}
        if isinstance(data, dict):
            sent_msg_id = str(data.get("message_id") or data.get("msg_id") or "")
    except Exception:
        pass

    print(
        json.dumps(
            {
                "ok": True,
                "mode": "owner_bot_dm",
                "format": fmt_name,
                "chat_id": bot_dm["chat_id"],
                "chat_name": bot_dm["bot_name"],
                "owner_open_id": bot_dm["owner_open_id"],
                "msg_id": sent_msg_id,
            },
            ensure_ascii=False,
        )
    )
    if not args.no_log:
        pmo_cfg = cfg_data.get("pmo_collaboration") or {}
        log_path = Path(str(pmo_cfg.get("dispatch_log_file") or DEFAULT_DISPATCH_LOG)).expanduser()
        summary = (args.summary or args.title or text.replace("\n", " "))[:120]
        _append_dispatch_log(
            log_path,
            {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "action": args.kind,
                "chat_id": bot_dm["chat_id"],
                "chat_name": bot_dm["bot_name"],
                "reply_to": str(args.reply_to or args.quote or ""),
                "root_id": "",
                "sent_msg_id": sent_msg_id,
                "mode": "owner_bot_dm",
                "format": fmt_name,
                "source_thread": args.source_thread,
                "summary": summary,
            },
        )
    return 0


def _load_json_safe(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    try:
        platform_compat.atomic_write_text(
            path,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )
    except Exception:
        pass


def _resolve_bot_group_oc_chat_id(
    cfg_data: Dict[str, Any],
    chat_id: str,
    chat_name: str,
    cache_path: Path = DEFAULT_BOT_CHATS_CACHE,
) -> str:
    """Resolve numeric group `chat_id` to `oc_xxx` ONLY if the configured bot is a member of that group."""
    cid = str(chat_id or "").strip()
    if cid.startswith("oc_"):
        return cid
    bot_info = decision_gate.get_bot_identity(cfg_data)
    known_map = bot_info["group_oc_chat_ids"]
    if cid in known_map:
        return known_map[cid]

    cname = (chat_name or "").strip()
    if not cname:
        return ""

    now_ts = int(time.time())
    cache = _load_json_safe(cache_path)
    if int(cache.get("updated_ts") or 0) + BOT_CHATS_CACHE_TTL_SECS >= now_ts:
        by_name = cache.get("by_name") if isinstance(cache.get("by_name"), dict) else {}
        if cname in by_name:
            return str(by_name[cname] or "")
        return ""

    # Refresh bot chat membership list via lark-cli
    lark_cli = _find_lark_cli()
    try:
        proc = subprocess.run(
            [lark_cli, "im", "+chat-list", "--as", "bot", "--page-size", "100", "--format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=20,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        if proc.returncode != 0:
            return ""
        data = json.loads(proc.stdout)
        chats = ((data.get("data") or {}).get("chats") or []) if isinstance(data, dict) else []
        by_name: Dict[str, str] = {}
        for ch in chats:
            if not isinstance(ch, dict):
                continue
            n = str(ch.get("name") or "").strip()
            oc = str(ch.get("chat_id") or "").strip()
            if n and oc.startswith("oc_"):
                by_name[n] = oc
        _save_json_atomic(cache_path, {"updated_ts": now_ts, "by_name": by_name})
        return str(by_name.get(cname) or "")
    except Exception:
        return ""


def _topic_has_bot_activity(
    db_path: Path,
    chat_id: str,
    topic_root: str,
    bot_info: Dict[str, Any],
) -> Tuple[bool, str]:
    """Return (True, reason) if topic_root mentioned @bot or bot already replied in this topic."""
    if not db_path.is_file() or not chat_id or not topic_root:
        return False, ""
    bot_ids = bot_info["bot_numeric_ids"]
    bot_names = bot_info["bot_names"]
    bot_mentions = bot_info["bot_mention_names"]
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT msg_id, sender_id, sender_name, content
            FROM messages
            WHERE chat_id = ? AND (msg_id = ? OR root_id = ? OR anchor = ?)
            ORDER BY id ASC
            LIMIT 80
            """,
            (str(chat_id), str(topic_root), str(topic_root), str(topic_root)),
        ).fetchall()
        saw_mention = False
        for r in rows:
            sid = str(r["sender_id"] or "").strip()
            sname = str(r["sender_name"] or "").strip()
            if (sid and sid in bot_ids) or (sname and sname in bot_names):
                return True, "bot_active_in_topic"
            txt = str(r["content"] or "")
            if any(nm and f"@{nm}" in txt for nm in bot_mentions):
                saw_mention = True
        if saw_mention:
            return True, "topic_root_bot_mention"
        return False, ""
    except Exception:
        return False, ""
    finally:
        con.close()


def _resolve_group_bot_reply(
    cfg_data: Dict[str, Any],
    db_path: Path,
    chat_id: str,
    reply_to: Optional[str],
    resolved: Dict[str, Any],
    as_mode: str,
    bot_chats_cache: Path = DEFAULT_BOT_CHATS_CACHE,
) -> Optional[Dict[str, Any]]:
    """Decide whether a group reply should be sent as bot via `lark-cli im +messages-reply --as bot`."""
    if as_mode == "user":
        return None

    cid = str(chat_id or "").strip()
    bot_info = decision_gate.get_bot_identity(cfg_data)
    force_topic_ids = _get_force_topic_chat_ids(cfg_data)
    is_group = (
        int(resolved.get("chat_type") or 0) in (2, 3)
        or cid in force_topic_ids
        or cid in bot_info["group_oc_chat_ids"]
    )
    if not is_group:
        return None

    oc_chat_id = _resolve_bot_group_oc_chat_id(
        cfg_data, cid, str(resolved.get("chat_name") or ""), cache_path=bot_chats_cache
    )
    if not oc_chat_id:
        if as_mode == "bot":
            return {
                "error": "BOT_NOT_IN_CHAT",
                "chat_id": cid,
                "chat_name": str(resolved.get("chat_name") or ""),
                "bot_name": bot_info["bot_name"],
            }
        return None

    reason = ""
    if as_mode == "bot":
        reason = "explicit_as_bot"
    else:
        bi = cfg_data.get("bot_identity") if isinstance(cfg_data.get("bot_identity"), dict) else {}
        auto_on_mention = bool(bi.get("auto_reply_as_bot_on_mention", True))
        auto_in_bot_topics = bool(bi.get("auto_reply_as_bot_in_bot_topics", True))
        bot_mentions = bot_info["bot_mention_names"]

        if auto_on_mention and reply_to:
            rm = _lookup_message(db_path, str(reply_to))
            if rm and any(nm and f"@{nm}" in str(rm.get("content") or "") for nm in bot_mentions):
                reason = "reply_to_bot_mention"

        if not reason and auto_in_bot_topics:
            topic_root = str(resolved.get("root") or reply_to or resolved.get("quote") or "").strip()
            if topic_root:
                has_bot, trea = _topic_has_bot_activity(db_path, cid, topic_root, bot_info)
                if has_bot:
                    reason = trea

        if not reason:
            return None

    reply_in_thread = bool(resolved.get("root"))
    target_numeric_id = str(resolved.get("root") or reply_to or resolved.get("quote") or "").strip()
    return {
        "oc_chat_id": oc_chat_id,
        "bot_name": bot_info["bot_name"],
        "reason": reason,
        "reply_in_thread": reply_in_thread,
        "target_numeric_id": target_numeric_id,
    }


def _match_om_id_in_messages(
    messages: List[Dict[str, Any]],
    position: int,
    content_snippet: str,
) -> str:
    if position > 0:
        pos_s = str(position)
        for m in messages:
            if str(m.get("message_position") or "") == pos_s:
                mid = str(m.get("message_id") or "")
                if mid.startswith("om_"):
                    return mid
    needle = (content_snippet or "").replace("[富文本]", "").strip()[:24]
    if needle:
        for m in messages:
            if needle in str(m.get("content") or ""):
                mid = str(m.get("message_id") or "")
                if mid.startswith("om_"):
                    return mid
    return ""


def _query_bot_chat_messages(
    oc_chat_id: str,
    page_size: int = 30,
    start_iso: Optional[str] = None,
    end_iso: Optional[str] = None,
) -> List[Dict[str, Any]]:
    lark_cli = _find_lark_cli()
    cmd = [
        lark_cli,
        "im",
        "+chat-messages-list",
        "--chat-id",
        oc_chat_id,
        "--as",
        "bot",
        "--no-reactions",
        "--page-size",
        str(max(5, min(page_size, 50))),
        "--format",
        "json",
    ]
    if start_iso:
        cmd.extend(["--start", start_iso])
    if end_iso:
        cmd.extend(["--end", end_iso])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=25,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        if proc.returncode != 0:
            return []
        data = json.loads(proc.stdout)
        return list(((data.get("data") or {}).get("messages") or [])) if isinstance(data, dict) else []
    except Exception:
        return []


def _cache_om_id(cache_path: Path, numeric_id: str, om_id: str) -> None:
    if not numeric_id or not om_id.startswith("om_"):
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = cache_path.with_suffix(".lock")
        with open(lock_path, "a+", encoding="utf-8") as lf:
            with platform_compat.file_lock(lf, exclusive=True):
                data = _load_json_safe(cache_path)
                mapping = data.get("map") if isinstance(data.get("map"), dict) else {}
                mapping[str(numeric_id)] = str(om_id)
                if len(mapping) > 2000:
                    keys = list(mapping.keys())[-1500:]
                    mapping = {k: mapping[k] for k in keys}
                _save_json_atomic(cache_path, {"map": mapping, "updated_ts": int(time.time())})
    except Exception:
        pass


def _resolve_om_message_id(
    db_path: Path,
    oc_chat_id: str,
    target_numeric_id: str,
    cache_path: Path = DEFAULT_OM_ID_CACHE,
) -> str:
    tid = str(target_numeric_id or "").strip()
    if not tid:
        return ""
    if tid.startswith("om_"):
        return tid

    # 1. Fast path: local cache
    cache = _load_json_safe(cache_path)
    mapping = cache.get("map") if isinstance(cache.get("map"), dict) else {}
    cached = str(mapping.get(tid) or "")
    if cached.startswith("om_"):
        return cached

    # 2. Look up position & create_time in messages.db
    meta = _lookup_message(db_path, tid)
    pos = int((meta or {}).get("position") or 0)
    ct = int((meta or {}).get("create_time") or 0)
    if ct > 10_000_000_000:
        ct //= 1000
    snippet = str((meta or {}).get("content") or "")

    # 3. Targeted time-window query (works for topics of any age in 1 fast call)
    if ct > 0:
        start_iso = datetime.fromtimestamp(ct - 120, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = datetime.fromtimestamp(ct + 120, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        msgs = _query_bot_chat_messages(oc_chat_id, page_size=30, start_iso=start_iso, end_iso=end_iso)
        found = _match_om_id_in_messages(msgs, pos, snippet)
        if found:
            _cache_om_id(cache_path, tid, found)
            return found

    # 4. Fallback: latest 30 messages in group
    msgs = _query_bot_chat_messages(oc_chat_id, page_size=30)
    found = _match_om_id_in_messages(msgs, pos, snippet)
    if found:
        _cache_om_id(cache_path, tid, found)
        return found

    return ""


def _send_group_bot_reply(
    bot_target: Dict[str, Any],
    text: str,
    title: Optional[str],
    args: argparse.Namespace,
    cfg_data: Dict[str, Any],
    env_cfg: larkx_watch.EnvConfig,
    resolved: Dict[str, Any],
    om_cache_path: Path = DEFAULT_OM_ID_CACHE,
) -> Optional[int]:
    """Deliver a group reply as bot via `lark-cli im +messages-reply --as bot`.

    Returns an integer exit code when handled, or `None` when `--as auto` should gracefully
    fall back to personal-account `larkx_watch.py send` (e.g. if `om_message_id` cannot be resolved).
    """
    if bot_target.get("error"):
        print(json.dumps({"ok": False, **bot_target}, ensure_ascii=False), file=sys.stderr)
        return 1

    bot_info = decision_gate.get_bot_identity(cfg_data)
    lcg_policy = _get_live_guard_policy(cfg_data)
    reply_in_thread = bool(bot_target.get("reply_in_thread"))
    guard_block = None
    if not args.force_after_owner and lcg_policy["enabled"] and int(args.live_guard_secs or 0) > 0:
        guard_block = larkx_watch._check_owner_live_chat_guard(
            env_cfg,
            chat_id=str(args.chat_id),
            quote_id=resolved.get("quote"),
            effective_root_id=resolved.get("root") or args.reply_to,
            reply_in_thread=reply_in_thread,
            live_guard_secs=int(args.live_guard_secs),
            reply_to_msg_id=args.reply_to or resolved.get("quote"),
            bot_sender_ids=bot_info["bot_numeric_ids"],
            bot_sender_names=bot_info["bot_names"],
            only_block_after_message=lcg_policy["only_block_after_message"],
            after_ts=getattr(args, "after_ts", None),
        )

    if args.execute and guard_block is not None:
        print(json.dumps(guard_block, ensure_ascii=False, indent=2))
        return 2

    oc_chat_id = str(bot_target["oc_chat_id"])
    target_num = str(bot_target.get("target_numeric_id") or "")
    om_id = ""
    if target_num:
        om_id = _resolve_om_message_id(env_cfg.db_path, oc_chat_id, target_num, cache_path=om_cache_path)
        if not om_id:
            if getattr(args, "as_identity", "auto") == "bot":
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": "OM_MESSAGE_ID_UNRESOLVED",
                            "chat_id": str(args.chat_id),
                            "oc_chat_id": oc_chat_id,
                            "target_numeric_id": target_num,
                        },
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 1
            print(
                f"WARN feishu_reply: could not resolve om_message_id for {target_num} in {oc_chat_id}; falling back to user mode",
                file=sys.stderr,
            )
            return None

    bi = cfg_data.get("bot_identity") if isinstance(cfg_data.get("bot_identity"), dict) else {}
    default_group_card = bool(bi.get("default_group_card", True))
    use_card = _should_use_bot_card(
        text, title, args, is_group=True, default_group_card=default_group_card
    )
    lark_cli = _find_lark_cli()

    if om_id:
        base_cmd = [lark_cli, "im", "+messages-reply", "--as", "bot", "--message-id", om_id]
        if reply_in_thread:
            base_cmd.append("--reply-in-thread")
        mode_name = "group_bot_topic_reply" if reply_in_thread else "group_bot_quote_reply"
    else:
        base_cmd = [lark_cli, "im", "+messages-send", "--as", "bot", "--chat-id", oc_chat_id]
        mode_name = "group_bot_direct_message"

    if use_card:
        payload = _build_bot_card_json(text, title)
        fmt_name = "bot_card"
        cmd = [*base_cmd, "--msg-type", "interactive", "--content", "-", "--format", "json"]
    elif args.format == "plain":
        payload = text
        fmt_name = "bot_text"
        cmd = [*base_cmd, "--text", "-", "--format", "json"]
    else:
        payload = text
        if title and title.strip() and not payload.lstrip().startswith("#"):
            payload = f"### {title.strip()}\n\n{payload}"
        fmt_name = "bot_markdown"
        cmd = [*base_cmd, "--markdown", "-", "--format", "json"]

    if not args.execute:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dry_run": True,
                    "identity": "bot",
                    "bot_name": bot_target["bot_name"],
                    "bot_reason": bot_target["reason"],
                    "mode": mode_name,
                    "format": fmt_name,
                    "chat_id": str(args.chat_id),
                    "oc_chat_id": oc_chat_id,
                    "chat_name": resolved.get("chat_name") or "",
                    "reply_in_thread": reply_in_thread,
                    "om_reply_to": om_id,
                    "live_chat_guard": guard_block or {"blocked": False},
                    "cmd": cmd,
                    "preview": payload[:400],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    proc = subprocess.run(
        cmd,
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=platform_compat.utf8_env(),
        timeout=40,
        **platform_compat.subprocess_hidden_kwargs(),
    )
    if proc.returncode != 0 and use_card:
        fb_md = text
        if title and title.strip() and not fb_md.lstrip().startswith("#"):
            fb_md = f"### {title.strip()}\n\n{fb_md}"
        fb_cmd = [*base_cmd, "--markdown", "-", "--format", "json"]
        proc = subprocess.run(
            fb_cmd,
            input=fb_md,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=40,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        fmt_name = "bot_markdown_fallback"

    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        if raw_out:
            print(raw_out)
        if raw_err:
            print(raw_err, file=sys.stderr)
        return proc.returncode

    sent_msg_id = ""
    try:
        parsed = json.loads(raw_out)
        data = parsed.get("data") if isinstance(parsed, dict) else {}
        if isinstance(data, dict):
            sent_msg_id = str(data.get("message_id") or data.get("msg_id") or "")
    except Exception:
        pass

    print(
        json.dumps(
            {
                "ok": True,
                "identity": "bot",
                "bot_name": bot_target["bot_name"],
                "bot_reason": bot_target["reason"],
                "mode": mode_name,
                "format": fmt_name,
                "chat_id": str(args.chat_id),
                "oc_chat_id": oc_chat_id,
                "chat_name": resolved.get("chat_name") or "",
                "reply_in_thread": reply_in_thread,
                "om_reply_to": om_id,
                "msg_id": sent_msg_id,
            },
            ensure_ascii=False,
        )
    )
    if not args.no_log:
        pmo_cfg = cfg_data.get("pmo_collaboration") or {}
        log_path = Path(str(pmo_cfg.get("dispatch_log_file") or DEFAULT_DISPATCH_LOG)).expanduser()
        summary = (args.summary or args.title or text.replace("\n", " "))[:120]
        _append_dispatch_log(
            log_path,
            {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "action": args.kind,
                "identity": "bot",
                "bot_name": bot_target["bot_name"],
                "bot_reason": bot_target["reason"],
                "chat_id": str(args.chat_id),
                "oc_chat_id": oc_chat_id,
                "chat_name": resolved.get("chat_name") or "",
                "reply_to": str(args.reply_to or args.quote or ""),
                "om_reply_to": om_id,
                "root_id": str(resolved.get("root") or ""),
                "sent_msg_id": sent_msg_id,
                "mode": mode_name,
                "format": fmt_name,
                "source_thread": args.source_thread,
                "summary": summary,
            },
        )
    return 0


def main() -> int:
    platform_compat.ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Unified guarded Feishu reply wrapper")
    parser.add_argument("--chat-id", required=True, help="Numeric Feishu chat_id")
    parser.add_argument("--reply-to", default=None, help="Target msg_id being replied to (auto-resolves topic/quote/@)")
    parser.add_argument("--root", default=None, help="Explicit topic root msg_id (optional)")
    parser.add_argument("--quote", default=None, help="Explicit quote msg_id (optional)")
    parser.add_argument("--at", action="append", default=[], help="Explicit @mention user_id[:DisplayName] (repeatable)")
    parser.add_argument("--no-auto-at", action="store_true", help="Disable auto @mention on quote")
    parser.add_argument("--as", dest="as_identity", choices=["auto", "user", "bot"], default="auto", help="Reply identity: auto (bot on @bot / bot-topic / bot-DM, else user), bot, or user")
    parser.add_argument("--title", default=None, help="Rich-text title for medium/long replies")
    parser.add_argument("--format", choices=["auto", "rich", "plain"], default="auto")
    parser.add_argument("--text", default=None, help="Inline reply text")
    parser.add_argument("--text-file", default=None, help="Path to UTF-8 file containing reply text")
    parser.add_argument("--text-stdin", action="store_true", help="Read reply text from stdin")
    parser.add_argument("--force-after-owner", action="store_true", help="Bypass live_chat_guard ONLY for owner_ai_summon")
    parser.add_argument("--live-guard-secs", type=int, default=None, help="Override live_chat_guard window_secs (default from config.json or 180)")
    parser.add_argument("--after-ts", type=float, default=None, help="Unix timestamp (seconds or ms) of trigger event for live_chat_guard strict-after check")
    parser.add_argument("--source-thread", default="", help="Caller T3 thread_id for audit log")
    parser.add_argument("--summary", default="", help="Short summary for dispatch log")
    parser.add_argument("--kind", default="direct_reply", help="Audit log action kind (e.g. direct_reply, instant_ack)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--no-log", action="store_true", help="Skip appending to feishu-dispatch-log.jsonl")
    parser.add_argument("--execute", action="store_true", help="Actually send message (without this, runs dry-run)")
    args = parser.parse_args()

    text = _read_text(args).rstrip("\n")
    if not text.strip():
        print("Error: reply text is empty.", file=sys.stderr)
        return 1

    cfg_path = Path(args.config).expanduser()
    cfg_data = _load_config(cfg_path)
    lcg_policy = _get_live_guard_policy(cfg_data)
    if args.live_guard_secs is None:
        args.live_guard_secs = lcg_policy["window_secs"] if lcg_policy["enabled"] else 0

    # Auto-route owner <-> bot DM through real bot push instead of user-mode self-DM
    if args.as_identity != "user":
        bot_dm = _resolve_owner_bot_dm(cfg_data, str(args.chat_id))
        if bot_dm is not None:
            return _send_owner_bot_dm(bot_dm, text, args.title, args, cfg_data)

    env_cfg = larkx_watch.EnvConfig()
    my_uid = env_cfg.my_user_id()

    resolved = _resolve_threading(
        cfg_data=cfg_data,
        db_path=env_cfg.db_path,
        my_uid=my_uid,
        chat_id=str(args.chat_id),
        reply_to=args.reply_to,
        explicit_root=args.root,
        explicit_quote=args.quote,
        explicit_at=args.at,
    )

    # Auto-route group @BotName & bot-replied topics through bot via lark-cli --as bot
    bot_target = _resolve_group_bot_reply(
        cfg_data=cfg_data,
        db_path=env_cfg.db_path,
        chat_id=str(args.chat_id),
        reply_to=args.reply_to,
        resolved=resolved,
        as_mode=args.as_identity,
    )
    if bot_target is not None:
        bot_rc = _send_group_bot_reply(
            bot_target=bot_target,
            text=text,
            title=args.title,
            args=args,
            cfg_data=cfg_data,
            env_cfg=env_cfg,
            resolved=resolved,
        )
        if bot_rc is not None:
            return bot_rc

    fmt = _choose_format(args.format, text, args.title)

    cmd = _build_send_cmd(
        chat_id=str(args.chat_id),
        root=resolved["root"],
        quote=resolved["quote"],
        at_list=resolved["at"],
        fmt=fmt,
        title=args.title,
        force_after_owner=args.force_after_owner,
        live_guard_secs=int(args.live_guard_secs or 0),
        execute=args.execute,
        no_auto_at=args.no_auto_at,
        guard_reply_to=args.reply_to or resolved["quote"],
        only_block_after_message=lcg_policy["only_block_after_message"],
        guard_after_ts=args.after_ts,
    )

    proc = subprocess.run(
        cmd,
        input=text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=platform_compat.utf8_env(),
        timeout=40,
        **platform_compat.subprocess_hidden_kwargs(),
    )
    used_fallback = False

    # Automatic 502 fallback when topic --root send fails on Feishu gateway
    combined_err = f"{proc.stdout}\n{proc.stderr}"
    if (
        args.execute
        and proc.returncode != 0
        and proc.returncode != 2
        and resolved["root"]
        and "502" in combined_err
    ):
        fallback_quote = args.reply_to or args.quote or resolved["root"]
        fb_cmd = _build_send_cmd(
            chat_id=str(args.chat_id),
            root=None,
            quote=fallback_quote,
            at_list=resolved["at"],
            fmt=fmt,
            title=args.title,
            force_after_owner=args.force_after_owner,
            live_guard_secs=int(args.live_guard_secs or 0),
            execute=True,
            no_auto_at=args.no_auto_at,
            guard_reply_to=args.reply_to or fallback_quote,
            only_block_after_message=lcg_policy["only_block_after_message"],
            guard_after_ts=args.after_ts,
        )
        proc = subprocess.run(
            fb_cmd,
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=40,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        used_fallback = True

    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)

    if args.execute and proc.returncode == 0 and not args.no_log:
        sent_msg_id = ""
        try:
            last_line = proc.stdout.strip().splitlines()[-1]
            parsed = json.loads(last_line)
            sent_msg_id = str(parsed.get("msg_id") or "")
        except Exception:
            pass
        pmo_cfg = cfg_data.get("pmo_collaboration") or {}
        log_path = Path(str(pmo_cfg.get("dispatch_log_file") or DEFAULT_DISPATCH_LOG)).expanduser()
        summary = (args.summary or args.title or text.replace("\n", " "))[:120]
        _append_dispatch_log(
            log_path,
            {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "action": args.kind,
                "chat_id": str(args.chat_id),
                "chat_name": resolved["chat_name"],
                "reply_to": str(args.reply_to or args.quote or ""),
                "root_id": str(resolved["root"] or ""),
                "sent_msg_id": sent_msg_id,
                "mode": resolved["mode"] + ("+502_fallback" if used_fallback else ""),
                "format": fmt,
                "source_thread": args.source_thread,
                "summary": summary,
            },
        )

    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
