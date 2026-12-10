#!/usr/bin/env python3
"""Concurrent-safe state & auto-binding CLI for Feishu auto-sharded router pool.

Eliminates boilerplate and race conditions across parallel router lanes (`main_inbox`,
sharded pools, and dedicated VIP direct routes):
- `pull --lane <name>`: returns only unprocessed events (`id > last_processed_id`) enriched with
  existing bindings from `auto-bindings.json` + static config bindings + keyword project hint.
- `bind --key <key> --thread-id <tid>`: `flock`-protected atomic upsert into `auto-bindings.json`
  with automatic TTL/size pruning.
- `ack --lane <name> --last-id <id>`: atomically advances `<lane>-processed.json` and runs an
  immediate tail-check on `<lane>-queue.jsonl` so zero tail events are missed.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import avatar_paths  # noqa: E402
import decision_gate  # noqa: E402
import larkx_watch  # noqa: E402
import platform_compat  # noqa: E402

STATE_DIR = avatar_paths.get_state_dir()
CONFIG_PATH = avatar_paths.get_config_path()
DISPATCH_LOG_FILE = avatar_paths.get_dispatch_log_path()
BINDINGS_FILE = STATE_DIR / "auto-bindings.json"
BINDINGS_LOCK = STATE_DIR / "auto-bindings.lock"
DEFAULT_OWNER_COMMAND_CHAT_IDS: Set[str] = set()
LEGACY_MASTER_THREAD_ID = ""


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json_atomic(path: Path, data: Any) -> None:
    platform_compat.atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
    )


def _resolve_lane_files(lane: str, cfg: Dict[str, Any]) -> Tuple[Path, Path]:
    # Check auto_shard_pool first
    pool = cfg.get("auto_shard_pool") or {}
    for sh in (pool.get("shards") or []):
        if isinstance(sh, dict) and str(sh.get("name") or "") == lane:
            q = Path(str(sh.get("queue_file") or (STATE_DIR / f"{lane}-queue.jsonl"))).expanduser()
            p = Path(str(sh.get("processed_cursor_file") or (STATE_DIR / f"{lane}-processed.json"))).expanduser()
            return q, p
    # Check direct_webhook_routes
    for r in (cfg.get("direct_webhook_routes") or []):
        if isinstance(r, dict) and str(r.get("name") or "") == lane:
            q = Path(str(r.get("queue_file") or (STATE_DIR / f"{lane}-queue.jsonl"))).expanduser()
            p = Path(str(r.get("processed_cursor_file") or (STATE_DIR / f"{lane}-processed.json"))).expanduser()
            return q, p
    if lane == "main_inbox":
        return STATE_DIR / "inbox-queue.jsonl", STATE_DIR / "processed_cursor.json"
    return STATE_DIR / f"{lane}-queue.jsonl", STATE_DIR / f"{lane}-processed.json"


def _read_processed_cursors(proc_path: Path) -> Tuple[int, int, int]:
    """Return (last_processed_id, last_processed_reaction_id, last_pulled_reaction_id)."""
    data = _load_json(proc_path, {})
    if not isinstance(data, dict):
        return 0, 0, 0

    def _int_from(keys: Tuple[str, ...]) -> int:
        for k in keys:
            v = data.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, str) and v.isdigit():
                return int(v)
        return 0

    msg_id = _int_from(("last_processed_id", "last_id"))
    react_id = _int_from(("last_processed_reaction_id",))
    pulled_react_id = _int_from(("last_pulled_reaction_id",))
    return msg_id, react_id, max(react_id, pulled_react_id)


def _read_processed_id(proc_path: Path) -> int:
    msg_id, _, _ = _read_processed_cursors(proc_path)
    return msg_id


def _read_unprocessed_events(
    queue_path: Path,
    last_processed_id: int,
    last_processed_reaction_id: int = 0,
) -> List[Dict[str, Any]]:
    if not queue_path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    seen_keys = set()
    for line in queue_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        events = obj.get("events") if isinstance(obj, dict) else None
        if not isinstance(events, list):
            continue
        for ev in events:
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("event_kind") or "message").strip().lower()
            if kind == "reaction":
                rid = int(ev.get("reaction_id") or 0)
                if rid > last_processed_reaction_id:
                    key = ("reaction", rid, str(ev.get("msg_id") or ""))
                    if key not in seen_keys:
                        seen_keys.add(key)
                        out.append(ev)
                continue
            eid = int(ev.get("id") or 0)
            is_alert = bool(obj.get("system_alert")) or (ev.get("gate") or {}).get("category") == "system_alert"
            if is_alert or eid > last_processed_id:
                key = ("message", eid, str(ev.get("msg_id") or ""))
                if key not in seen_keys:
                    seen_keys.add(key)
                    out.append(ev)
    out.sort(
        key=lambda e: (
            str(e.get("time") or ""),
            0 if str(e.get("event_kind") or "message") != "reaction" else 1,
            int(e.get("id") or 0),
            int(e.get("reaction_id") or 0),
        )
    )
    return out


def _compute_binding_key(ev: Dict[str, Any]) -> Tuple[str, str]:
    chat_id = str(ev.get("chat_id") or "")
    chat_type = str(ev.get("chat_type") or "").upper()
    topic_key = str(ev.get("root_id") or ev.get("anchor") or ev.get("msg_id") or "")
    # Only group/topic threads auto-bind by topic_key. P2P chats intentionally do NOT
    # permanently bind to one thread so topic switches never cross-contaminate old threads.
    if chat_type in ("GROUP", "TOPIC", "TOPIC_GROUP") and topic_key:
        return f"topic:{chat_id}:{topic_key}", topic_key
    return "", topic_key


def _match_project_hint(ev: Dict[str, Any], cfg: Dict[str, Any]) -> Optional[Dict[str, str]]:
    haystack = " ".join(
        [
            str(ev.get("chat_name") or ""),
            str(ev.get("sender_name") or ""),
            str(ev.get("content") or ""),
            str((ev.get("gate") or {}).get("route_hint") or ""),
        ]
    ).lower()
    for pr in (cfg.get("project_routes") or []):
        if not isinstance(pr, dict):
            continue
        for kw in (pr.get("keywords") or []):
            if kw and str(kw).lower() in haystack:
                return {"project_id": str(pr.get("project_id") or ""), "title": str(pr.get("title") or "")}
    return None


def _fetch_recent_chat_context(db_path: Path, chat_id: str, root_id: str, up_to_id: int, limit: int = 6) -> List[Dict[str, Any]]:
    """Read last N messages from local messages.db so stateless shards + new threads never lose context."""
    if not chat_id or not db_path.is_file():
        return []
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        if root_id:
            rows = con.execute(
                """
                SELECT id, msg_id, sender_name, direction, msg_type_name, create_time, content
                FROM messages
                WHERE chat_id = ? AND (root_id = ? OR msg_id = ?) AND id <= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(chat_id), str(root_id), str(root_id), int(up_to_id or 10**12), int(limit)),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT id, msg_id, sender_name, direction, msg_type_name, create_time, content
                FROM messages
                WHERE chat_id = ? AND id <= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(chat_id), int(up_to_id or 10**12), int(limit)),
            ).fetchall()
        out = []
        for r in reversed(rows):
            out.append(
                {
                    "id": int(r["id"]),
                    "msg_id": str(r["msg_id"] or ""),
                    "time": larkx_watch.format_ts(r["create_time"]),
                    "dir": str(r["direction"] or ""),
                    "sender": str(r["sender_name"] or ""),
                    "type": str(r["msg_type_name"] or ""),
                    "content": str(r["content"] or "").replace("\n", " / ")[:240],
                }
            )
        return out
    except Exception:
        return []
    finally:
        con.close()


def _owner_command_chat_ids(cfg: Optional[Dict[str, Any]] = None) -> Set[str]:
    out = set(DEFAULT_OWNER_COMMAND_CHAT_IDS)
    if isinstance(cfg, dict):
        dm = cfg.get("owner_bot_dm") or {}
        if isinstance(dm, dict):
            for cid in (dm.get("chat_ids") or []):
                if str(cid).strip():
                    out.add(str(cid).strip())
    return out


def _extract_event_epoch(ev: Dict[str, Any]) -> float:
    """Extract unix epoch seconds (float, preserving ms precision) from an event dict."""
    event_kind = str(ev.get("event_kind") or "message").strip().lower()
    if event_kind == "reaction":
        react_meta = ev.get("reaction") if isinstance(ev.get("reaction"), dict) else {}
        ts = larkx_watch._norm_epoch_secs(react_meta.get("action_time"))
        if ts > 0.0:
            return ts
    raw_ct = ev.get("create_time")
    if raw_ct is not None:
        ts = larkx_watch._norm_epoch_secs(raw_ct)
        if ts > 0.0:
            return ts
    react_meta = ev.get("reaction") if isinstance(ev.get("reaction"), dict) else {}
    raw_act = react_meta.get("action_time")
    if raw_act is not None:
        ts = larkx_watch._norm_epoch_secs(raw_act)
        if ts > 0.0:
            return ts
    time_str = str(ev.get("time") or "").strip()
    if time_str:
        try:
            return float(datetime.strptime(time_str, "%Y-%m-%d %H:%M:%S").timestamp())
        except Exception:
            pass
    return 0.0


def _is_owner_msg_after_event(
    owner_msg: Dict[str, Any],
    *,
    ev_ts: float,
    ev_msg_id: str = "",
    ev_db_id: int = 0,
) -> bool:
    """Compare owner_msg against a trigger event using exact float timestamps before tie-breakers."""
    m_mid = str(owner_msg.get("msg_id") or "").strip()
    if ev_msg_id and m_mid and m_mid == ev_msg_id:
        return False
    m_ts = larkx_watch._norm_epoch_secs(owner_msg.get("create_time"))
    m_id = int(owner_msg.get("id") or 0)
    if ev_ts > 0.0 and m_ts > 0.0:
        if m_ts > ev_ts:
            return True
        if m_ts < ev_ts:
            return False
        if ev_msg_id and m_mid.isdigit() and ev_msg_id.isdigit():
            return int(m_mid) > int(ev_msg_id)
        if ev_db_id > 0:
            return m_id > ev_db_id
        return True
    if ev_msg_id and m_mid.isdigit() and ev_msg_id.isdigit():
        return int(m_mid) > int(ev_msg_id)
    if ev_db_id > 0:
        return m_id > ev_db_id
    return False


def check_event_live_chat_guard(
    env_cfg: larkx_watch.EnvConfig,
    ev: Dict[str, Any],
    live_guard_secs: int = 180,
    owner_command_chat_ids: Optional[Set[str]] = None,
    only_block_after_message: bool = True,
) -> Dict[str, Any]:
    """Pre-emptive live_chat_guard check for an inbound event before queueing or launching a thread.

    Rules:
    - Never blocks `owner_ai_summon`, outgoing messages, system alerts, or owner bot-DM chats.
    - When `only_block_after_message=True` (default), blocks regular inbound messages ONLY if the
      owner manually replied strictly AFTER this message (preserving millisecond float precision so
      out-of-order SQLite row IDs never invert ordering).
    - Falls back to the `live_guard_secs` recency window only when `only_block_after_message=False`
      or when no target message reference is available.
    - For explicit `inbound_ai_summon` (colleague explicitly typed 'ai ...'), only blocks if
      owner already stepped in and replied *after* this message.
    """
    direction = str(ev.get("direction") or "").lower()
    event_kind = str(ev.get("event_kind") or "message").strip().lower()
    gate = ev.get("gate") or {}
    category = str(gate.get("category") or "")
    chat_id = str(ev.get("chat_id") or "").strip()
    cmd_chats = owner_command_chat_ids if owner_command_chat_ids is not None else DEFAULT_OWNER_COMMAND_CHAT_IDS

    if (
        not chat_id
        or direction != "in"
        or category in ("owner_ai_summon", "owner_ai_topic_followup", "owner_reaction_approval", "system_alert")
        or chat_id in cmd_chats
    ):
        return {"blocked": False}

    msg_id = str(ev.get("msg_id") or "").strip()
    root_id = str(ev.get("root_id") or "").strip()
    chat_type = str(ev.get("chat_type") or "").upper()
    is_group = chat_type in ("GROUP", "TOPIC", "TOPIC_GROUP")
    in_topic = bool(is_group and ((root_id and root_id != msg_id) or str(ev.get("scope") or "").lower() == "topic" or int(ev.get("position") or 0) == -3))
    eff_root = root_id or (msg_id if is_group else None)
    ev_id = int(ev.get("id") or 0)
    ev_ts = _extract_event_epoch(ev)

    try:
        guard = larkx_watch._check_owner_live_chat_guard(
            env_cfg,
            chat_id=chat_id,
            quote_id=msg_id or None,
            effective_root_id=eff_root,
            reply_in_thread=in_topic,
            live_guard_secs=live_guard_secs,
            reply_to_msg_id=msg_id or None,
            only_block_after_message=only_block_after_message,
            after_ts=ev_ts if ev_ts > 0.0 else None,
            after_db_id=ev_id if (event_kind != "reaction" and ev_id > 0) else None,
        )
    except Exception:
        return {"blocked": False}

    if not guard:
        return {"blocked": False}

    owner_msgs = guard.get("owner_messages") or []
    if event_kind == "reaction":
        # For colleague reactions on our recent message (e.g. owner sent at 21:11, colleague clicked DONE at 21:12),
        # only block if owner manually sent a *subsequent* message AFTER the reaction happened.
        react_meta = ev.get("reaction") if isinstance(ev.get("reaction"), dict) else {}
        act_ts = larkx_watch._norm_epoch_secs(react_meta.get("action_time"))
        target_row_id = int(ev.get("target_msg_row_id") or 0)
        after_msgs = []
        for m in owner_msgs:
            m_ts = larkx_watch._norm_epoch_secs(m.get("create_time"))
            m_id = int(m.get("id") or 0)
            if act_ts > 0.0 and m_ts > 0.0:
                if m_ts > act_ts or (m_ts == act_ts and (target_row_id <= 0 or m_id != target_row_id)):
                    after_msgs.append(m)
            elif target_row_id > 0 and m_id > target_row_id:
                after_msgs.append(m)
        if not after_msgs:
            return {"blocked": False, "bypassed_for": "reaction_owner_prior_only"}
        owner_msgs = after_msgs
    elif category in ("inbound_ai_summon", "inbound_bot_summon"):
        after_msgs = [
            m
            for m in owner_msgs
            if _is_owner_msg_after_event(m, ev_ts=ev_ts, ev_msg_id=msg_id, ev_db_id=ev_id)
        ]
        if not after_msgs:
            return {"blocked": False, "bypassed_for": f"{category}_owner_prior_only"}
        owner_msgs = after_msgs

    top = owner_msgs[0] if owner_msgs else {}
    return {
        "blocked": True,
        "reason": str(top.get("reason") or guard.get("reason") or "owner_live_chat"),
        "owner_messages": owner_msgs[:3],
    }


def _lookup_dispatch_history_hints(
    log_path: Path,
    chat_id: str,
    sender_name: str,
    exclude_threads: Optional[Set[str]] = None,
    limit: int = 3,
) -> List[Dict[str, str]]:
    """Scan recent feishu-dispatch-log.jsonl entries to surface prior threads that handled this chat/person."""
    if not log_path.is_file():
        return []
    excluded = {LEGACY_MASTER_THREAD_ID} if LEGACY_MASTER_THREAD_ID else set()
    if exclude_threads:
        excluded.update(t for t in exclude_threads if t)
    hits: List[Dict[str, str]] = []
    seen = set()
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]
    except Exception:
        return []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        obj_cid = str(obj.get("chat_id") or "")
        obj_txt = json.dumps(obj, ensure_ascii=False)
        if (chat_id and obj_cid == chat_id) or (sender_name and len(sender_name) >= 2 and sender_name in obj_txt):
            tid = str(obj.get("source_thread") or obj.get("target_thread_id") or obj.get("thread_id") or "").strip()
            if not tid or tid.startswith("daemon:") or tid in excluded:
                continue
            if tid in seen:
                continue
            seen.add(tid)
            hits.append(
                {
                    "thread_id": tid,
                    "ts": str(obj.get("ts") or ""),
                    "summary": str(obj.get("summary") or obj.get("title") or obj.get("note") or "")[:120],
                }
            )
            if len(hits) >= limit:
                break
    return hits


def _enrich_events(events: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    auto_data = _load_json(BINDINGS_FILE, {"bindings": {}})
    auto_bindings = auto_data.get("bindings") if isinstance(auto_data, dict) else {}
    if not isinstance(auto_bindings, dict):
        auto_bindings = {}

    perms = cfg.get("permissions") or {}
    static_topics = perms.get("topic_thread_bindings") or {}
    static_chats = cfg.get("chat_thread_bindings") or {}
    pmo_cfg = cfg.get("pmo_collaboration") or {}
    dispatch_log = Path(str(pmo_cfg.get("dispatch_log_file") or DISPATCH_LOG_FILE)).expanduser()
    env_cfg = larkx_watch.EnvConfig()
    db_path = env_cfg.db_path
    cmd_chats = _owner_command_chat_ids(cfg)
    exclude_threads = {
        str(cfg.get("master_thread_id") or "").strip(),
        str(cfg.get("legacy_master_thread_id") or "").strip(),
        LEGACY_MASTER_THREAD_ID,
    }
    live_guard_cfg = perms.get("live_chat_guard") or {}
    live_guard_enabled = bool(live_guard_cfg.get("enabled", True))
    live_guard_secs = int(live_guard_cfg.get("window_secs") or 180)
    live_guard_only_after = bool(live_guard_cfg.get("only_block_after_message", True))
    bot_info = decision_gate.get_bot_identity(cfg)
    bot_mentions = bot_info["bot_mention_names"]
    bot_group_oc_map = bot_info["group_oc_chat_ids"]

    enriched: List[Dict[str, Any]] = []
    for ev in events:
        chat_id = str(ev.get("chat_id") or "")
        sender_name = str(ev.get("sender_name") or "")
        root_id = str(ev.get("root_id") or "")
        bkey, topic_key = _compute_binding_key(ev)

        bound = None
        if topic_key and topic_key in static_topics:
            st = static_topics[topic_key]
            bound = {
                "source": "static_topic",
                "thread_id": st.get("thread_id"),
                "project_id": st.get("project_id"),
                "title": st.get("topic_name"),
            }
        elif chat_id in static_chats:
            sc = static_chats[chat_id]
            bound = {
                "source": "static_chat",
                "thread_id": sc.get("thread_id"),
                "project_id": sc.get("project_id"),
                "title": sc.get("chat_name"),
            }
        elif bkey and bkey.startswith("topic:") and bkey in auto_bindings:
            ab = auto_bindings[bkey]
            bound = {
                "source": "auto_topic_binding",
                "thread_id": ab.get("thread_id"),
                "project_id": ab.get("project_id"),
                "title": ab.get("title"),
                "updated_at": ab.get("updated_at"),
            }

        item = dict(ev)
        item["binding_key"] = bkey
        item["topic_key"] = topic_key
        item["bound"] = bound
        item["project_hint"] = _match_project_hint(ev, cfg)
        content_str = str(ev.get("content") or "")
        is_bot_mention = any(nm and f"@{nm}" in content_str for nm in bot_mentions)
        chat_type_upper = str(ev.get("chat_type") or "").upper()
        if chat_id in cmd_chats:
            reply_identity = "bot"
        elif chat_type_upper in ("GROUP", "TOPIC", "TOPIC_GROUP") and chat_id in bot_group_oc_map:
            if is_bot_mention:
                reply_identity = "bot"
            else:
                tinfo = decision_gate.is_ai_or_bot_active_topic(db_path, ev, cfg=cfg)
                reply_identity = "bot" if tinfo.get("bot_involved") else "user"
        else:
            reply_identity = "user"
        item["bot_summon"] = bool(is_bot_mention)
        item["reply_identity"] = reply_identity
        if live_guard_enabled:
            lcg = check_event_live_chat_guard(
                env_cfg,
                ev,
                live_guard_secs=live_guard_secs,
                owner_command_chat_ids=cmd_chats,
                only_block_after_message=live_guard_only_after,
            )
        else:
            lcg = {"blocked": False}
        item["owner_live_chat"] = lcg
        if lcg.get("blocked"):
            item["skip_recommended"] = True
        ctx_up_to = 10**12 if str(ev.get("event_kind") or "message") == "reaction" else int(ev.get("id") or 0)
        item["recent_chat_context"] = _fetch_recent_chat_context(
            db_path, chat_id, root_id, ctx_up_to, limit=8
        )
        if bound is None:
            item["history_thread_hints"] = _lookup_dispatch_history_hints(
                dispatch_log, chat_id, sender_name, exclude_threads=exclude_threads, limit=5
            )
        enriched.append(item)
    return enriched


def cmd_pull(args: argparse.Namespace) -> int:
    cfg = _load_json(Path(args.config).expanduser(), {})
    queue_path, proc_path = _resolve_lane_files(args.lane, cfg)
    last_proc, last_proc_react, last_pulled_react = _read_processed_cursors(proc_path)
    events = _read_unprocessed_events(queue_path, last_proc, last_proc_react)
    enriched = _enrich_events(events, cfg)
    msg_ids = [int(e.get("id") or 0) for e in enriched if str(e.get("event_kind") or "message") != "reaction"]
    react_ids = [int(e.get("reaction_id") or 0) for e in enriched if str(e.get("event_kind") or "message") == "reaction"]
    max_id = max(msg_ids, default=last_proc)
    max_react_id = max(react_ids, default=last_proc_react)
    if max_react_id > last_pulled_react:
        prev_data = _load_json(proc_path, {})
        if not isinstance(prev_data, dict):
            prev_data = {}
        prev_data["last_processed_id"] = last_proc
        prev_data["last_processed_reaction_id"] = last_proc_react
        prev_data["last_pulled_reaction_id"] = max_react_id
        prev_data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_json_atomic(proc_path, prev_data)
    guarded_count = sum(1 for e in enriched if (e.get("owner_live_chat") or {}).get("blocked"))
    print(
        json.dumps(
            {
                "lane": args.lane,
                "last_processed_id": last_proc,
                "last_processed_reaction_id": last_proc_react,
                "max_event_id": max_id,
                "max_reaction_id": max_react_id,
                "count": len(enriched),
                "actionable_count": len(enriched) - guarded_count,
                "live_chat_guarded_count": guarded_count,
                "events": enriched,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _upsert_topic_binding(
    key: str,
    thread_id: str,
    project_id: str = "",
    chat_id: str = "",
    title: str = "",
    force: bool = False,
) -> Dict[str, Any]:
    key = str(key or "").strip()
    if not key.startswith("topic:") and not force:
        return {
            "ok": False,
            "skipped": True,
            "key": key,
            "reason": "P2P/chat keys are no longer auto-bound permanently to prevent cross-topic routing; only topic:* keys are bound.",
        }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(BINDINGS_LOCK, "a+", encoding="utf-8") as lf:
        with platform_compat.file_lock(lf, exclusive=True):
            data = _load_json(BINDINGS_FILE, {"bindings": {}})
            bindings = data.get("bindings") if isinstance(data, dict) else {}
            if not isinstance(bindings, dict):
                bindings = {}

            now_ts = int(time.time())
            now_iso = datetime.now().isoformat(timespec="seconds")
            bindings[key] = {
                "thread_id": thread_id,
                "project_id": project_id or "",
                "chat_id": chat_id or "",
                "title": title or "",
                "updated_ts": now_ts,
                "updated_at": now_iso,
            }

            # Prune bindings older than 14 days and keep newest 500
            cutoff = now_ts - 14 * 86400
            filtered = {
                k: v
                for k, v in bindings.items()
                if isinstance(v, dict) and int(v.get("updated_ts") or now_ts) >= cutoff
            }
            if len(filtered) > 500:
                sorted_items = sorted(
                    filtered.items(),
                    key=lambda kv: int(kv[1].get("updated_ts") or 0),
                    reverse=True,
                )[:500]
                filtered = dict(sorted_items)

            _save_json_atomic(BINDINGS_FILE, {"bindings": filtered, "updated_at": now_iso})
            return {"ok": True, "key": key, "thread_id": thread_id, "total_bindings": len(filtered)}


def cmd_bind(args: argparse.Namespace) -> int:
    res = _upsert_topic_binding(
        key=args.key,
        thread_id=args.thread_id,
        project_id=args.project_id or "",
        chat_id=args.chat_id or "",
        title=args.title or "",
        force=bool(getattr(args, "force", False)),
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    """Launch a new top-level T3 thread in an explicit target projectId via t3_thread_launch.

    Unlike `create_threads` (which always inherits the caller's project), `t3_thread_launch`
    places the thread directly into the requested `projectId` and workspace.
    """
    project_id = str(args.project_id or "").strip()
    title = str(args.title or "").strip()
    if not project_id:
        print(json.dumps({"ok": False, "error": "--project-id is required"}, ensure_ascii=False))
        return 1
    if not title:
        print(json.dumps({"ok": False, "error": "--title is required"}, ensure_ascii=False))
        return 1

    prompt: Optional[str] = None
    if args.prompt is not None:
        prompt = args.prompt
    elif args.prompt_file:
        prompt = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    elif args.prompt_stdin:
        prompt = sys.stdin.read()

    node_bin = os.environ.get("T3_ACP_MCP_NODE", "").strip()
    entrypoint = os.environ.get("T3_ACP_MCP_ENTRYPOINT", "").strip()
    if not node_bin:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "T3_ACP_MCP_NODE env var is missing; must be run inside a T3 agent shell.",
                },
                ensure_ascii=False,
            )
        )
        return 1

    model_selection: Dict[str, Any] = {
        "provider": args.provider,
        "instanceId": args.provider,
        "model": args.model,
    }
    if args.thought_level:
        model_selection["options"] = [{"id": "thought_level", "value": args.thought_level}]

    payload: Dict[str, Any] = {
        "projectId": project_id,
        "title": title,
        "runtimeMode": args.runtime_mode,
        "interactionMode": args.interaction_mode,
        "modelSelection": model_selection,
    }
    if prompt is not None and prompt.strip():
        payload["message"] = prompt
    if args.client_request_id:
        payload["clientRequestId"] = args.client_request_id

    cmd = [node_bin]
    if entrypoint:
        cmd.append(entrypoint)
    cmd.extend(["acp-mcp-call", "t3_thread_launch", json.dumps(payload, ensure_ascii=False)])

    env = platform_compat.utf8_env()
    env["ELECTRON_RUN_AS_NODE"] = "1"
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=45,
        **platform_compat.subprocess_hidden_kwargs(),
    )
    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()

    if proc.returncode != 0:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"acp-mcp-call exited {proc.returncode}",
                    "stdout": raw_out[:500],
                    "stderr": raw_err[:500],
                },
                ensure_ascii=False,
            )
        )
        return proc.returncode

    parsed: Dict[str, Any] = {}
    try:
        parsed = json.loads(raw_out)
    except Exception:
        print(
            json.dumps(
                {"ok": False, "error": "non-JSON output from acp-mcp-call", "stdout": raw_out[:500]},
                ensure_ascii=False,
            )
        )
        return 1

    if parsed.get("isError"):
        print(json.dumps({"ok": False, "error": "t3_thread_launch returned isError", "raw": parsed}, ensure_ascii=False))
        return 1

    sc = parsed.get("structuredContent") or {}
    if not isinstance(sc, dict) or not sc:
        for c in (parsed.get("content") or []):
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                try:
                    sc = json.loads(c["text"])
                    break
                except Exception:
                    pass

    thread_obj = sc.get("thread") if isinstance(sc.get("thread"), dict) else sc
    thread_id = str(thread_obj.get("threadId") or sc.get("threadId") or "").strip()
    actual_project_id = str(thread_obj.get("projectId") or sc.get("projectId") or "").strip()
    link = str(thread_obj.get("link") or sc.get("link") or "").strip()
    run_id = str(sc.get("runId") or thread_obj.get("latestRunId") or "").strip()

    bind_result = None
    if args.bind_key and thread_id:
        bind_result = _upsert_topic_binding(
            key=args.bind_key,
            thread_id=thread_id,
            project_id=actual_project_id or project_id,
            chat_id=args.chat_id or "",
            title=title,
        )

    out: Dict[str, Any] = {
        "ok": bool(thread_id),
        "thread_id": thread_id,
        "project_id": actual_project_id,
        "requested_project_id": project_id,
        "project_matched": (actual_project_id == project_id) if actual_project_id else None,
        "title": title,
        "link": link,
        "run_id": run_id,
    }
    if bind_result is not None:
        out["bind"] = bind_result
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if thread_id else 1


def cmd_ack(args: argparse.Namespace) -> int:
    cfg = _load_json(Path(args.config).expanduser(), {})
    queue_path, proc_path = _resolve_lane_files(args.lane, cfg)
    prev_id, prev_react, prev_pulled_react = _read_processed_cursors(proc_path)
    new_id = max(prev_id, int(args.last_id))
    explicit_react = getattr(args, "last_reaction_id", None)
    if explicit_react is not None:
        new_react = max(prev_react, int(explicit_react))
    elif int(args.last_id) >= prev_id and prev_pulled_react > prev_react:
        new_react = prev_pulled_react
    else:
        new_react = prev_react

    remaining = _read_unprocessed_events(queue_path, new_id, new_react)
    enriched = _enrich_events(remaining, cfg) if remaining else []
    rem_react_ids = [int(e.get("reaction_id") or 0) for e in enriched if str(e.get("event_kind") or "message") == "reaction"]
    next_pulled_react = max(rem_react_ids, default=new_react)

    _save_json_atomic(
        proc_path,
        {
            "last_processed_id": new_id,
            "last_processed_reaction_id": new_react,
            "last_pulled_reaction_id": max(new_react, next_pulled_react),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        },
    )
    guarded_count = sum(1 for e in enriched if (e.get("owner_live_chat") or {}).get("blocked"))
    print(
        json.dumps(
            {
                "ok": True,
                "lane": args.lane,
                "last_processed_id": new_id,
                "last_processed_reaction_id": new_react,
                "remaining_count": len(enriched),
                "remaining_actionable_count": len(enriched) - guarded_count,
                "remaining_live_chat_guarded_count": guarded_count,
                "remaining_events": enriched,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> int:
    platform_compat.ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Concurrent-safe router state helper")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pull = sub.add_parser("pull", help="Pull unprocessed events enriched with auto-bindings & live_chat_guard")
    p_pull.add_argument("--lane", required=True)
    p_pull.set_defaults(func=cmd_pull)

    p_bind = sub.add_parser("bind", help="Upsert a group topic -> thread_id auto-binding (topic:* only)")
    p_bind.add_argument("--key", required=True)
    p_bind.add_argument("--thread-id", required=True)
    p_bind.add_argument("--project-id", default="")
    p_bind.add_argument("--chat-id", default="")
    p_bind.add_argument("--title", default="")
    p_bind.add_argument("--force", action="store_true", help="Force bind non-topic key")
    p_bind.set_defaults(func=cmd_bind)

    p_launch = sub.add_parser("launch", help="Launch a new T3 thread in an explicit target projectId via t3_thread_launch")
    p_launch.add_argument("--project-id", required=True, help="Target real business projectId")
    p_launch.add_argument("--title", required=True, help="Thread title")
    p_launch.add_argument("--prompt", default=None, help="Initial prompt inline")
    p_launch.add_argument("--prompt-file", default=None, help="Initial prompt from UTF-8 file")
    p_launch.add_argument("--prompt-stdin", action="store_true", help="Read initial prompt from stdin")
    env_vals = avatar_paths.get_env_values()
    default_provider = os.environ.get("FEISHU_AVATAR_DEFAULT_PROVIDER") or env_vals.get("FEISHU_AVATAR_DEFAULT_PROVIDER") or "anthropic"
    default_model = os.environ.get("FEISHU_AVATAR_DEFAULT_MODEL") or env_vals.get("FEISHU_AVATAR_DEFAULT_MODEL") or "claude-sonnet-4-5"
    default_thought = os.environ.get("FEISHU_AVATAR_DEFAULT_THOUGHT_LEVEL") or env_vals.get("FEISHU_AVATAR_DEFAULT_THOUGHT_LEVEL") or "high"
    p_launch.add_argument("--provider", default=default_provider)
    p_launch.add_argument("--model", default=default_model)
    p_launch.add_argument("--thought-level", default=default_thought, choices=["low", "medium", "high", "xhigh"])
    p_launch.add_argument("--runtime-mode", default="full-access", choices=["approval-required", "auto-accept-edits", "auto", "full-access"])
    p_launch.add_argument("--interaction-mode", default="default", choices=["default", "plan"])
    p_launch.add_argument("--bind-key", default="", help="Optional topic:* key to bind atomically after launch")
    p_launch.add_argument("--chat-id", default="", help="Optional chat_id metadata for topic binding")
    p_launch.add_argument("--client-request-id", default="", help="Optional idempotency key")
    p_launch.set_defaults(func=cmd_launch)

    p_ack = sub.add_parser("ack", help="Advance lane processed cursor and tail-check for new events")
    p_ack.add_argument("--lane", required=True)
    p_ack.add_argument("--last-id", type=int, required=True)
    p_ack.add_argument("--last-reaction-id", type=int, default=None)
    p_ack.set_defaults(func=cmd_ack)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
