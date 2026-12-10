#!/usr/bin/env python3
"""Persistent Feishu inbox daemon (macOS LaunchAgent -> Multi-Lane T3 Code Webhooks).

Continuously:
1. Keeps the receive-only LarkAgentX WebSocket daemon (`larkx.cli listen`, NEVER `--agent`) alive.
2. Polls SQLite `messages.db` (read-only) for new P2P, @mention, and owner-AI-summon messages.
3. Filters messages through `decision_gate.py` (`config.json`).
4. Splits accepted events into independent concurrent lanes configured in
   `config.json` (`direct_webhook_routes` for VIP/dedicated lanes, plus
   the default `main_inbox` lane) with isolated queue/cursor/webhook files.
5. Uses a 3-cursor zero-race coalescing state machine per lane (`latest_queued_id`,
   `last_pushed_id`, `last_processed_id`) so:
   - Burst messages during an active turn are durably appended without spawning redundant
     duplicate wakeup webhooks in T3's queue;
   - As soon as `processed_cursor` catches up to `last_pushed_id` (or after `fallback_cooldown_secs`),
     any newly queued tail events immediately trigger a single clean wakeup (zero lost wakeups).
6. Optionally dispatches non-blocking Daemon-side instant ACK via `feishu_reply.py` (respecting
   `force_topic_chat_ids` and `live_chat_guard`) for new inbound questions on configured lanes.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import avatar_paths  # noqa: E402
import decision_gate  # noqa: E402
import larkx_watch  # noqa: E402
import platform_compat  # noqa: E402
import router_state  # noqa: E402

DEFAULT_STATE_DIR = avatar_paths.get_state_dir()
DEFAULT_WEBHOOK_CONFIG = DEFAULT_STATE_DIR / "webhook.json"
DEFAULT_CURSOR_FILE = DEFAULT_STATE_DIR / "cursor.json"
DEFAULT_REACTION_CURSOR_FILE = DEFAULT_STATE_DIR / "reaction-cursor.json"
DEFAULT_QUEUE_FILE = DEFAULT_STATE_DIR / "inbox-queue.jsonl"
DEFAULT_PROCESSED_CURSOR = DEFAULT_STATE_DIR / "processed_cursor.json"
DEFAULT_PUSH_STATE_FILE = DEFAULT_STATE_DIR / "lane-push-state.json"
DEFAULT_BACKFILL_STATE_FILE = DEFAULT_STATE_DIR / "backfill-state.json"
DEFAULT_LEGACY_CURSOR = (
    Path(tempfile.gettempdir()) / "larkx-inbox-cursor.json"
    if platform_compat.IS_WINDOWS
    else Path("/tmp/larkx-inbox-cursor.json")
)
DEFAULT_LOCK_FILE = DEFAULT_STATE_DIR / "daemon.lock"
DEFAULT_GATE_CONFIG = avatar_paths.get_config_path()
FEISHU_REPLY_PY = SCRIPT_DIR / "feishu_reply.py"
DEFAULT_MENTION_NAMES: List[str] = []

DEFAULT_BACKFILL_CFG: Dict[str, Any] = {
    "enabled": False,
    "interval_secs": 75.0,
    "feed_count": 40,
    "max_chats_per_run": 6,
    "max_positions_per_chat": 20,
    "max_age_secs": 3600,
    "detect_interior_gaps": True,
    "gap_window_positions": 10,
    "gap_active_window_secs": 1800,
    "error_backoff_max_secs": 600.0,
}

DEFAULT_HEALTH_CFG: Dict[str, Any] = {
    "enabled": True,
    "stale_heartbeat_secs": 180.0,
    "startup_grace_secs": 90.0,
    "restart_cooldown_secs": 300.0,
    "readonly_db_window_secs": 120.0,
}

_STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    _log(f"Received signal {signum}; shutting down gracefully.")


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if sys.stdout is not None:
        print(f"[{ts}] {msg}", flush=True)


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as e:
        _log(f"WARN failed reading {path}: {e}")
        return None


def _save_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    platform_compat.atomic_write_text(
        path,
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
    )


def _save_cursor(path: Path, last_id: int, mirror_path: Optional[Path] = None) -> None:
    payload = (
        json.dumps(
            {
                "last_id": int(last_id),
                "chat_ids": [],
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    platform_compat.atomic_write_text(path, payload)
    if mirror_path is not None:
        try:
            platform_compat.atomic_write_text(mirror_path, payload)
        except Exception:
            pass


def _init_cursor(cursor_path: Path, legacy_path: Path, db_path: Path) -> int:
    cur = larkx_watch._load_state(cursor_path)
    if cur is not None:
        return cur
    legacy = larkx_watch._load_state(legacy_path)
    if legacy is not None:
        _save_cursor(cursor_path, legacy, mirror_path=legacy_path)
        _log(f"Seeded durable cursor from {legacy_path}: last_id={legacy}")
        return legacy
    con = larkx_watch.open_ro_db(db_path)
    try:
        last_id = int(con.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0])
    finally:
        con.close()
    _save_cursor(cursor_path, last_id, mirror_path=legacy_path)
    _log(f"Initialized durable cursor from messages.db MAX(id)={last_id}")
    return last_id


def _read_processed_cursors(path: Path) -> Tuple[int, int]:
    """Return (last_processed_id, last_processed_reaction_id)."""
    data = _load_json(path)
    if not data:
        return 0, 0

    def _int_from(keys: Tuple[str, ...]) -> int:
        for key in keys:
            val = data.get(key)
            if isinstance(val, int):
                return val
            if isinstance(val, str) and val.isdigit():
                return int(val)
        return 0

    return _int_from(("last_processed_id", "last_id")), _int_from(("last_processed_reaction_id",))


def _read_processed_cursor(path: Path) -> int:
    msg_id, _ = _read_processed_cursors(path)
    return msg_id


def _save_reaction_cursor(path: Path, last_reaction_id: int) -> None:
    _save_json_atomic(
        path,
        {
            "last_reaction_id": int(last_reaction_id),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        },
    )


def _init_reaction_cursor(cursor_path: Path, db_path: Path) -> int:
    data = _load_json(cursor_path)
    if isinstance(data, dict):
        val = data.get("last_reaction_id")
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    last_id = 0
    if db_path.is_file():
        con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=5.0)
        try:
            tbl = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='message_reactions'"
            ).fetchone()
            if tbl is not None:
                last_id = int(con.execute("SELECT COALESCE(MAX(id), 0) FROM message_reactions").fetchone()[0])
        except Exception:
            last_id = 0
        finally:
            con.close()
    _save_reaction_cursor(cursor_path, last_id)
    _log(f"Initialized durable reaction cursor last_reaction_id={last_id}")
    return last_id


def _post_webhook(webhook_cfg: Dict[str, Any], payload: Dict[str, Any], timeout: float = 20.0) -> Tuple[bool, int, str]:
    url = str(webhook_cfg.get("webhook_url") or "").strip()
    secret = str(webhook_cfg.get("secret") or "").strip()
    sig_header = str(webhook_cfg.get("signature_header") or "x-feishu-inbox-sig").strip()
    sig_prefix = str(webhook_cfg.get("signature_prefix") or "sha256=")
    if not url or not secret:
        return False, 0, "missing webhook_url or secret"

    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "Content-Type": "application/json",
            sig_header: f"{sig_prefix}{digest}",
            "User-Agent": "feishu-inbox-daemon/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            body = resp.read().decode("utf-8", errors="replace")[:300]
            return (200 <= status < 300), status, body
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return False, int(e.code), err_body
    except Exception as e:
        return False, 0, str(e)


def _append_queue(queue_path: Path, payload: Dict[str, Any]) -> None:
    try:
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        with open(queue_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        # Keep queue bounded (trim to last 200 entries if > 500 lines)
        lines = queue_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > 500:
            platform_compat.atomic_write_text(queue_path, "\n".join(lines[-200:]) + "\n")
    except Exception as e:
        _log(f"WARN failed appending queue {queue_path}: {e}")


_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _has_recent_log_pattern(
    log_path: Optional[Path],
    now: float,
    patterns: Tuple[str, ...],
    window_secs: float = 120.0,
) -> bool:
    if log_path is None or not log_path.is_file():
        return False
    lowered_pats = tuple(p.lower() for p in patterns if p)
    if not lowered_pats:
        return False
    try:
        size = log_path.stat().st_size
        with open(log_path, "rb") as f:
            if size > 16384:
                f.seek(size - 16384)
            tail = f.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            low = line.lower()
            if not any(pat in low for pat in lowered_pats):
                continue
            m = _LOG_TS_RE.match(line.strip())
            if not m:
                continue
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
            if (now - ts) <= window_secs:
                return True
        return False
    except Exception:
        return False


def _has_recent_readonly_db_error(log_path: Optional[Path], now: float, window_secs: float = 120.0) -> bool:
    return _has_recent_log_pattern(
        log_path,
        now,
        ("attempt to write a readonly database",),
        window_secs=window_secs,
    )


def _log_file_size(log_path: Optional[Path]) -> int:
    if log_path is None or not log_path.is_file():
        return 0
    try:
        return max(0, int(log_path.stat().st_size))
    except OSError:
        return 0


def _scan_log_since_offset(
    log_path: Optional[Path],
    start_offset: int,
    patterns: Tuple[str, ...],
    max_read_bytes: int = 1_048_576,
) -> Tuple[bool, int]:
    """Scan newly appended bytes in `log_path` after `start_offset` (resets to 0 on rotation/truncation).

    Matches any line containing any pattern regardless of whether the line has a timestamp prefix
    (e.g. Python traceback tail lines like `AuthExpired: session expired`).
    Returns `(matched, current_file_size)`.
    """
    if log_path is None or not log_path.is_file():
        return False, 0
    lowered_pats = tuple(p.lower() for p in patterns if p)
    try:
        size = max(0, int(log_path.stat().st_size))
        eff_offset = max(0, int(start_offset))
        if size < eff_offset:
            eff_offset = 0
        if not lowered_pats or size <= eff_offset:
            return False, size
        read_start = max(eff_offset, size - max(1024, int(max_read_bytes)))
        with open(log_path, "rb") as f:
            f.seek(read_start)
            chunk = f.read(size - read_start).decode("utf-8", errors="replace")
        for line in chunk.splitlines():
            low = line.lower()
            if any(pat in low for pat in lowered_pats):
                return True, size
        return False, size
    except Exception:
        return False, max(0, int(start_offset))


def _has_recent_auth_expired_error(log_path: Optional[Path], now: float, window_secs: float = 120.0) -> bool:
    return _has_recent_log_pattern(
        log_path,
        now,
        ("auth_expired", "authexpired"),
        window_secs=window_secs,
    )


def _assess_listener_health(
    procs: List[Dict[str, Any]],
    health_path: Optional[Path],
    log_path: Optional[Path],
    now: float,
    health_cfg: Optional[Dict[str, Any]] = None,
    listener_seen_since_ts: float = 0.0,
    health_file_seen: bool = False,
    log_start_offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate whether receive-only larkx.cli listen is healthy, down, or wedged/stale.

    Upstream standard `larkx 2.1.0` does not emit `listener_health.json`. When that file has
    never existed, health checks gracefully degrade to process-liveness + incremental log-offset
    monitoring (catching even timestamp-less `AuthExpired` traceback lines without re-reading
    historical log entries) instead of falsely restarting healthy listeners after `stale_heartbeat_secs`.
    """
    if not procs:
        return {"healthy": False, "action": "start", "reason": "not_running"}
    if any(p.get("has_agent") for p in procs):
        return {"healthy": False, "action": "warn_agent", "reason": "agent_mode_running"}

    cfg = dict(DEFAULT_HEALTH_CFG)
    if isinstance(health_cfg, dict):
        cfg.update(health_cfg)
    if not cfg.get("enabled", True):
        return {"healthy": True, "action": "ok", "reason": "health_check_disabled"}

    stale_secs = max(60.0, float(cfg.get("stale_heartbeat_secs") or 180.0))
    grace_secs = max(15.0, float(cfg.get("startup_grace_secs") or 90.0))
    ro_window = max(30.0, float(cfg.get("readonly_db_window_secs") or 120.0))

    next_log_offset: Optional[int] = None
    if log_start_offset is not None:
        auth_hit, next_log_offset = _scan_log_since_offset(
            log_path,
            int(log_start_offset),
            ("auth_expired", "authexpired"),
        )
    else:
        auth_hit = _has_recent_auth_expired_error(log_path, now, window_secs=ro_window)

    def _with_offset(res: Dict[str, Any]) -> Dict[str, Any]:
        if next_log_offset is not None:
            res["log_offset"] = next_log_offset
        return res

    if _has_recent_readonly_db_error(log_path, now, window_secs=ro_window):
        return _with_offset({"healthy": False, "action": "restart", "reason": "readonly_database_handle"})

    if auth_hit:
        return _with_offset({"healthy": False, "action": "restart", "reason": "auth_expired_in_log"})

    if listener_seen_since_ts > 0 and (now - listener_seen_since_ts) < grace_secs:
        return _with_offset({"healthy": True, "action": "ok", "reason": "startup_grace"})

    health_exists = bool(health_path is not None and health_path.is_file())
    if not health_exists and not health_file_seen:
        return _with_offset({"healthy": True, "action": "ok", "reason": "process_alive_no_health_file"})

    running_pids = {int(p["pid"]) for p in procs if p.get("pid")}
    hdata = _load_json(health_path) if health_exists else None
    if isinstance(hdata, dict) and int(hdata.get("pid") or 0) in running_pids:
        state = str(hdata.get("state") or "")
        updated_at = float(hdata.get("updated_at") or 0.0)
        last_alive = max(
            float(hdata.get("last_heartbeat_ok_ts") or 0.0),
            float(hdata.get("last_frame_ts") or 0.0),
            float(hdata.get("connected_at") or 0.0),
            updated_at,
        )
        if state in ("disconnected", "heartbeat_failed", "connecting") and updated_at > 0:
            age = now - updated_at
            if age >= stale_secs:
                return _with_offset(
                    {
                        "healthy": False,
                        "action": "restart",
                        "reason": f"state={state}_stale({int(age)}s)",
                    }
                )
        if last_alive > 0 and (now - last_alive) >= stale_secs:
            return _with_offset(
                {
                    "healthy": False,
                    "action": "restart",
                    "reason": f"heartbeat_stale({int(now - last_alive)}s)",
                }
            )
        return _with_offset({"healthy": True, "action": "ok", "reason": "healthy_heartbeat"})

    # Health file previously existed or exists with stale PID after long runtime -> wedged
    if listener_seen_since_ts > 0 and (now - listener_seen_since_ts) >= max(grace_secs, stale_secs):
        return _with_offset(
            {
                "healthy": False,
                "action": "restart",
                "reason": "health_file_missing_or_pid_mismatch",
            }
        )
    return _with_offset({"healthy": True, "action": "ok", "reason": "waiting_health_file"})


def _ensure_receive_only_listener(
    last_alert_ts: float,
    webhook_cfg_path: Path,
    *,
    cfg: Optional[larkx_watch.EnvConfig] = None,
    gate_cfg: Optional[Dict[str, Any]] = None,
    health_state: Optional[Dict[str, Any]] = None,
    queue_file: Optional[Path] = None,
) -> Tuple[float, bool]:
    """Ensure receive-only listener is running AND healthy; auto-recover if down or wedged.

    Returns (updated_last_alert_ts, listener_was_started_or_restarted).
    """
    now = time.time()
    hs = health_state if isinstance(health_state, dict) else {}
    pid_path = cfg.pid_path if cfg is not None else None
    health_path = cfg.health_path if cfg is not None else None
    log_path = cfg.log_path if cfg is not None else None
    procs = larkx_watch.find_listener_procs(pid_path=pid_path)
    pids = tuple(sorted(int(p["pid"]) for p in procs if p.get("pid")))
    if pids != hs.get("last_pids"):
        hs["last_pids"] = pids
        hs["seen_since_ts"] = now if pids else 0.0
        hs["log_offset"] = _log_file_size(log_path)
    elif "log_offset" not in hs:
        hs["log_offset"] = _log_file_size(log_path)
    elif _log_file_size(log_path) < int(hs.get("log_offset") or 0):
        # Log file was rotated or truncated: scan from byte 0
        hs["log_offset"] = 0

    listener_cfg = (gate_cfg.get("listener") if isinstance(gate_cfg, dict) else {}) or {}
    hcfg = listener_cfg.get("health_check") if isinstance(listener_cfg, dict) else None
    if health_path is not None and health_path.is_file():
        hs["health_file_seen"] = True
    assessment = _assess_listener_health(
        procs,
        health_path,
        log_path,
        now,
        health_cfg=hcfg,
        listener_seen_since_ts=float(hs.get("seen_since_ts") or 0.0),
        health_file_seen=bool(hs.get("health_file_seen", False)),
        log_start_offset=int(hs.get("log_offset") or 0),
    )

    if assessment["action"] == "ok":
        if "log_offset" in assessment:
            hs["log_offset"] = int(assessment["log_offset"])
        return last_alert_ts, False
    if assessment["action"] == "warn_agent":
        _log(f"ERROR detected larkx listener with --agent flag: {procs}")
        return last_alert_ts, False

    if assessment["action"] == "restart":
        cooldown = float((hcfg or {}).get("restart_cooldown_secs") or DEFAULT_HEALTH_CFG["restart_cooldown_secs"])
        last_restart = float(hs.get("last_restart_ts") or 0.0)
        if now - last_restart < cooldown:
            _log(
                f"WARN LISTENER_UNHEALTHY reason={assessment['reason']} pids={list(pids)}; "
                f"in restart cooldown ({int(cooldown - (now - last_restart))}s left)"
            )
            return last_alert_ts, False
        _log(f"WARN LISTENER_UNHEALTHY reason={assessment['reason']} pids={list(pids)}; restarting receive-only listener...")
        hs["last_restart_ts"] = now
        try:
            stop_proc = subprocess.run(
                [sys.executable, str(SCRIPT_DIR / "larkx_watch.py"), "stop-listener", "--force"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=platform_compat.utf8_env(),
                timeout=15,
                **platform_compat.subprocess_hidden_kwargs(),
            )
            _log(f"stop-listener rc={stop_proc.returncode} out={(stop_proc.stdout or stop_proc.stderr or '').strip()[:300]}")
        except Exception as e:
            _log(f"WARN stop-listener exception: {e}")
    else:
        _log("WARN receive-only larkx.cli listen is down; invoking ensure-listener...")

    restarted = False
    try:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "larkx_watch.py"), "ensure-listener"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=50,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        out = (proc.stdout or proc.stderr or "").strip()
        _log(f"ensure-listener rc={proc.returncode} out={out[:400]}")
        hs["log_offset"] = _log_file_size(log_path)
        if proc.returncode == 0:
            restarted = True
            new_procs = larkx_watch.find_listener_procs(pid_path=pid_path)
            hs["last_pids"] = tuple(sorted(int(p["pid"]) for p in new_procs if p.get("pid")))
            hs["seen_since_ts"] = time.time()
        if assessment.get("reason") == "auth_expired_in_log" or (proc.returncode != 0 and "AUTH_EXPIRED" in out):
            now_alert = time.time()
            if now_alert - last_alert_ts >= 1800:
                payload = {
                    "kind": "feishu_inbox_events",
                    "event_id": f"auth-expired-{int(now_alert)}",
                    "daemon_ts": datetime.now().isoformat(timespec="seconds"),
                    "count": 1,
                    "system_alert": "LARKX_AUTH_EXPIRED",
                    "events": [
                        {
                            "id": 0,
                            "msg_id": "",
                            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "chat_id": "SYSTEM",
                            "chat_name": "LarkAgentX Listener",
                            "chat_type": "SYSTEM",
                            "sender_id": "",
                            "sender_name": "feishu-inbox-daemon",
                            "direction": "in",
                            "msg_type": "ALERT",
                            "has_media": False,
                            "root_id": "",
                            "parent_id": "",
                            "anchor": "",
                            "content": f"LarkAgentX WebSocket 登录态已失效（AUTH_EXPIRED），请提醒用户重新扫码/登录以恢复飞书实时监听。详情：{(out or assessment.get('reason', ''))[:240]}",
                            "gate": {
                                "layer": "daemon",
                                "category": "system_alert",
                                "route_hint": "user",
                                "reason": "AUTH_EXPIRED",
                            },
                            "formatted_line": "SYSTEM_ALERT: LARKX_AUTH_EXPIRED",
                        }
                    ],
                }
                _append_queue(queue_file or DEFAULT_QUEUE_FILE, payload)
                webhook_cfg = _load_json(webhook_cfg_path)
                if webhook_cfg:
                    ok, status, resp_text = _post_webhook(webhook_cfg, payload)
                    if ok:
                        last_alert_ts = now_alert
                        _log(f"ALERT_DELIVERED status={status} resp={resp_text}")
    except Exception as e:
        _log(f"ERROR ensure-listener exception: {e}")
    return last_alert_ts, restarted


def _collect_backfill_chat_sets(gate_cfg: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Derive (ignore_chat_ids, priority_chat_ids) from live feishu-inbox-config.json."""
    ignore: List[str] = []
    priority: List[str] = []

    def _add_unique(dst: List[str], val: Any) -> None:
        s = str(val or "").strip()
        if s and s not in dst:
            dst.append(s)

    listener = gate_cfg.get("listener") if isinstance(gate_cfg.get("listener"), dict) else {}
    dg = gate_cfg.get("decision_gate") if isinstance(gate_cfg.get("decision_gate"), dict) else {}
    perms = gate_cfg.get("permissions") if isinstance(gate_cfg.get("permissions"), dict) else {}
    rtp = perms.get("reply_threading_policy") if isinstance(perms.get("reply_threading_policy"), dict) else {}
    dm = gate_cfg.get("owner_bot_dm") if isinstance(gate_cfg.get("owner_bot_dm"), dict) else {}

    for cid in (dg.get("system_ignore_chat_ids") or []):
        _add_unique(ignore, cid)
    for cid in (listener.get("ignore_chat_ids") or []):
        _add_unique(ignore, cid)

    for cid in (listener.get("always_watch_chat_ids") or []):
        _add_unique(priority, cid)
    for cid in (dm.get("chat_ids") or []):
        _add_unique(priority, cid)
    for cid in (rtp.get("force_topic_chat_ids") or []):
        _add_unique(priority, cid)
    for route in (gate_cfg.get("direct_webhook_routes") or []):
        if isinstance(route, dict) and route.get("enabled", True):
            for cid in (route.get("chat_ids") or []):
                _add_unique(priority, cid)
    for route in (gate_cfg.get("bot_group_routes") or []):
        if isinstance(route, dict) and route.get("enabled", True):
            _add_unique(priority, route.get("chat_id"))

    return ignore, priority


class IncrementalBackfillRunner:
    """Non-blocking periodic active-feed incremental backfill with rate-limit backoff."""

    def __init__(
        self,
        state_file: Path = DEFAULT_BACKFILL_STATE_FILE,
        sync_fn: Any = None,
        log_fn: Any = None,
    ) -> None:
        self.state_file = state_file
        self._sync_fn = sync_fn or larkx_watch.sync_active_chats
        self._log = log_fn or _log
        self._lock = threading.Lock()
        self._running = False
        self.next_run_ts = 0.0
        self.consecutive_errors = 0
        self.last_summary: Optional[Dict[str, Any]] = None

    def _effective_cfg(self, gate_cfg: Dict[str, Any]) -> Dict[str, Any]:
        eff = dict(DEFAULT_BACKFILL_CFG)
        listener = gate_cfg.get("listener") if isinstance(gate_cfg.get("listener"), dict) else {}
        raw = listener.get("incremental_backfill") if isinstance(listener, dict) else None
        if isinstance(raw, dict):
            eff.update(raw)
        return eff

    def schedule_soon(self, delay_secs: float = 3.0) -> None:
        with self._lock:
            target = time.time() + max(0.0, float(delay_secs))
            if self.next_run_ts <= 0 or target < self.next_run_ts:
                self.next_run_ts = target

    def maybe_trigger(
        self,
        now: float,
        cfg: larkx_watch.EnvConfig,
        gate_cfg: Dict[str, Any],
        *,
        force: bool = False,
        synchronous: bool = False,
    ) -> bool:
        bcfg = self._effective_cfg(gate_cfg)
        if not bcfg.get("enabled", True):
            return False
        with self._lock:
            if self._running:
                return False
            if not force and now < self.next_run_ts:
                return False
            self._running = True

        ignore_ids, priority_ids = _collect_backfill_chat_sets(gate_cfg)
        interval = max(30.0, float(bcfg.get("interval_secs") or 75.0))
        max_backoff = max(interval, float(bcfg.get("error_backoff_max_secs") or 600.0))

        def _worker() -> None:
            t0 = time.time()
            try:
                res = self._sync_fn(
                    cfg,
                    feed_count=int(bcfg.get("feed_count") or 40),
                    max_chats=int(bcfg.get("max_chats_per_run") or 6),
                    max_positions_per_chat=int(bcfg.get("max_positions_per_chat") or 20),
                    max_age_secs=int(bcfg.get("max_age_secs") or 3600),
                    ignore_chat_ids=ignore_ids,
                    priority_chat_ids=priority_ids,
                    detect_interior_gaps=bool(bcfg.get("detect_interior_gaps", True)),
                    gap_window_positions=int(bcfg.get("gap_window_positions") or 10),
                    gap_active_window_secs=int(bcfg.get("gap_active_window_secs") or 1800),
                    state_file=self.state_file,
                )
            except Exception as e:
                res = {"ok": False, "error": f"exception:{e}"}

            elapsed = time.time() - t0
            with self._lock:
                self._running = False
                self.last_summary = res
                if res.get("ok") and not res.get("rate_limited"):
                    self.consecutive_errors = 0
                    self.next_run_ts = time.time() + interval
                else:
                    self.consecutive_errors += 1
                    backoff = min(max_backoff, interval * (2 ** min(self.consecutive_errors, 4)))
                    self.next_run_ts = time.time() + backoff

            if res.get("ok") and not res.get("rate_limited"):
                inserted = int(res.get("total_inserted") or 0)
                updated = int(res.get("total_updated") or 0)
                errs = res.get("errors") or []
                if inserted > 0 or updated > 0 or errs:
                    details = [
                        f"{d.get('chat_name') or d.get('chat_id')}({','.join(d.get('reasons') or [])}:+{d.get('inserted', 0)}/~{d.get('updated', 0)})"
                        for d in (res.get("details") or [])
                    ]
                    self._log(
                        f"BACKFILL_OK inserted={inserted} updated={updated} synced={res.get('synced_chats', 0)} "
                        f"api_calls={res.get('api_calls', 0)} elapsed={elapsed:.1f}s details={details}"
                        + (f" errs={errs}" if errs else "")
                    )
            else:
                backoff_rem = max(0, int(self.next_run_ts - time.time()))
                self._log(
                    f"WARN BACKFILL_FAILED err={res.get('error', 'unknown')} "
                    f"rate_limited={bool(res.get('rate_limited'))} auth_expired={bool(res.get('auth_expired'))} "
                    f"next_retry_in={backoff_rem}s elapsed={elapsed:.1f}s"
                )

        if synchronous:
            _worker()
        else:
            threading.Thread(target=_worker, name="feishu-backfill", daemon=True).start()
        return True


class ReactionBackfillRunner:
    """Low-frequency non-blocking fallback poll for recent message reactions (guards against WS drops)."""

    def __init__(self, sync_fn: Any = None, log_fn: Any = None) -> None:
        self._sync_fn = sync_fn or larkx_watch.sync_recent_reactions
        self._log = log_fn or _log
        self._lock = threading.Lock()
        self._running = False
        self.next_run_ts = 0.0
        self.consecutive_errors = 0
        self.last_summary: Optional[Dict[str, Any]] = None

    def schedule_soon(self, delay_secs: float = 10.0) -> None:
        with self._lock:
            target = time.time() + max(0.0, float(delay_secs))
            if self.next_run_ts <= 0 or target < self.next_run_ts:
                self.next_run_ts = target

    def maybe_trigger(
        self,
        now: float,
        cfg: larkx_watch.EnvConfig,
        gate_cfg: Dict[str, Any],
        *,
        force: bool = False,
        synchronous: bool = False,
    ) -> bool:
        rw_cfg = decision_gate.get_reaction_watch_config(gate_cfg)
        fb_cfg = rw_cfg.get("fallback_poll") or {}
        if not rw_cfg.get("enabled", True) or not fb_cfg.get("enabled", True):
            return False
        with self._lock:
            if self._running:
                return False
            if not force and now < self.next_run_ts:
                return False
            self._running = True

        ignore_ids, _ = _collect_backfill_chat_sets(gate_cfg)
        bot_info = decision_gate.get_bot_identity(gate_cfg)
        dm_cfg = gate_cfg.get("owner_bot_dm") if isinstance(gate_cfg.get("owner_bot_dm"), dict) else {}
        owner_dm_chats = sorted(
            {str(x).strip() for x in (dm_cfg.get("chat_ids") or []) if str(x).strip()}
        )
        interval = max(30.0, float(fb_cfg.get("interval_secs") or 90.0))
        max_backoff = max(interval, float(fb_cfg.get("error_backoff_max_secs") or 600.0))

        def _worker() -> None:
            t0 = time.time()
            try:
                res = self._sync_fn(
                    cfg,
                    lookback_secs=int(fb_cfg.get("lookback_secs") or 86400),
                    max_messages=int(fb_cfg.get("max_messages_per_run") or 30),
                    ignore_chat_ids=ignore_ids,
                    bot_numeric_ids=sorted(bot_info["bot_numeric_ids"]),
                    owner_dm_chat_ids=owner_dm_chats,
                )
            except Exception as e:
                res = {"ok": False, "error": f"exception:{e}"}

            elapsed = time.time() - t0
            with self._lock:
                self._running = False
                self.last_summary = res
                if res.get("ok") and not res.get("rate_limited"):
                    self.consecutive_errors = 0
                    self.next_run_ts = time.time() + interval
                else:
                    self.consecutive_errors += 1
                    backoff = min(max_backoff, interval * (2 ** min(self.consecutive_errors, 4)))
                    self.next_run_ts = time.time() + backoff

            if res.get("ok") and not res.get("rate_limited"):
                inserted = int(res.get("inserted") or 0)
                errs = res.get("errors") or []
                if inserted > 0 or errs:
                    self._log(
                        f"REACTION_BACKFILL_OK inserted={inserted} checked={res.get('checked_messages', 0)} "
                        f"fetched={res.get('fetched_reactions', 0)} elapsed={elapsed:.1f}s"
                        + (f" errs={errs}" if errs else "")
                    )
            else:
                backoff_rem = max(0, int(self.next_run_ts - time.time()))
                self._log(
                    f"WARN REACTION_BACKFILL_FAILED err={res.get('error', 'unknown')} "
                    f"rate_limited={bool(res.get('rate_limited'))} next_retry_in={backoff_rem}s elapsed={elapsed:.1f}s"
                )

        if synchronous:
            _worker()
        else:
            threading.Thread(target=_worker, name="feishu-reaction-backfill", daemon=True).start()
        return True


_OUTGOING_AI_SUMMON_RE = re.compile(
    r"^(?:@(?!ai(?![A-Za-z0-9./_-]))\S+\s+)*@?ai(?![A-Za-z0-9./_-])",
    re.IGNORECASE,
)
_AI_CASUAL_PREFIX_RE = re.compile(
    r"^(?:@(?!ai(?![A-Za-z0-9./_-]))\S+\s+)*ai\s*(?:写的|回的|刚回|做的|生成的|自动回复|太|好像|可能|是不是|确实|真|有点|挺)",
    re.IGNORECASE,
)
_AI_PROPER_NOUN_RE = re.compile(
    r"\b(?:Vertex|Open|Gemini|Claude|Grok|Mistral|DeepSeek)\s+AI\b",
    re.IGNORECASE,
)
_POST_TAG_RE = re.compile(r"\[(?:富文本|图片|视频|文件|语音|表情)\]")

# Owner dedicated bot DM chats (configured via `owner_bot_dm.chat_ids`): every outgoing
# message sent by the owner in these chats wakes the master directly without requiring "ai".
_OWNER_COMMAND_CHAT_IDS: set = set()


def _is_outgoing_ai_summon(row: Any, bot_mention_names: Optional[List[str]] = None) -> bool:
    """Detect intentional command-prefix owner AI summons while ignoring casual mentions like '这也太 ai 了'."""
    content = str(row["content"] or "").strip()
    if not content:
        return False
    b_mentions = bot_mention_names if bot_mention_names is not None else list(decision_gate.DEFAULT_BOT_NAMES)
    if any(nm and f"@{nm}" in content for nm in b_mentions):
        return True
    mtype_name = str(row["msg_type_name"] or "").upper()
    is_post = (mtype_name == "POST" or str(row["msg_type"] or "") == "2")
    cleaned = _POST_TAG_RE.sub(" ", content)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned) > 120:
        return False
    check_text = _AI_PROPER_NOUN_RE.sub(" ", cleaned).strip()
    if is_post:
        if "\n" in content.replace("[富文本]\n", "").replace("[富文本] \n", "").strip():
            non_empty_lines = [ln.strip() for ln in content.splitlines() if ln.strip() and ln.strip() != "[富文本]"]
            if len(non_empty_lines) > 2:
                return False
    if not _OUTGOING_AI_SUMMON_RE.match(check_text):
        return False
    if _AI_CASUAL_PREFIX_RE.match(check_text):
        return False
    return True


def _query_outgoing_ai_summons(
    db_path: Path,
    after_id: int,
    gate_cfg: Optional[Dict[str, Any]] = None,
    ai_sent_ids: Optional[set] = None,
    bindings_file: Optional[Path] = None,
) -> Tuple[List[Tuple[sqlite3.Row, str, str]], int]:
    """Scan new outgoing messages for owner bot/AI summons, bot DM commands, or follow-ups in AI/bot-active topics."""
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT id, msg_id, chat_id, chat_name, chat_type, scope, position,
                   root_id, parent_id, anchor,
                   sender_id, sender_name, msg_type, msg_type_name, content,
                   create_time, direction
            FROM messages
            WHERE id > ? AND direction = 'out'
            ORDER BY id ASC
            """,
            (after_id,),
        ).fetchall()
    finally:
        con.close()

    cfg_dict = gate_cfg if isinstance(gate_cfg, dict) else {}
    bot_info = decision_gate.get_bot_identity(cfg_dict)
    bot_mentions = bot_info["bot_mention_names"]
    bot_route_chats = bot_info["bot_route_chat_ids"]
    cmd_chats = set(_OWNER_COMMAND_CHAT_IDS)
    dm_cfg = cfg_dict.get("owner_bot_dm") if isinstance(cfg_dict.get("owner_bot_dm"), dict) else {}
    for x in (dm_cfg.get("chat_ids") or []):
        if str(x).strip():
            cmd_chats.add(str(x).strip())

    sent_ids = ai_sent_ids if ai_sent_ids is not None else larkx_watch._load_ai_sent_ids()
    max_id = after_id
    matched: List[Tuple[sqlite3.Row, str, str]] = []
    now_ts = time.time()
    for r in rows:
        rid = int(r["id"])
        if rid > max_id:
            max_id = rid
        sender = str(r["sender_name"] or "").strip()
        mid = str(r["msg_id"] or "").strip()
        # Strict anti-loop: skip AI's own sent messages (both synthetic "我" and WS-echoed rows in ai_sent_ids)
        if sender == "我" or (mid and mid in sent_ids):
            continue
        ts = int(r["create_time"] or 0)
        if ts > 10_000_000_000:
            ts //= 1000
        if ts > 0 and (now_ts - ts) > 600:
            continue
        content = str(r["content"] or "").strip()
        mtype_name = str(r["msg_type_name"] or "").upper()
        has_media = larkx_watch.has_media(mtype_name, content)
        cid = str(r["chat_id"] or "")
        if not content and not has_media:
            continue

        if cid in cmd_chats:
            matched.append((r, "owner_ai_summon", "用户在机器人私聊发指令"))
            continue

        has_bot_mention = any(nm and f"@{nm}" in content for nm in bot_mentions)
        # Avoid double-triggering master when owner explicitly summons the bot inside dedicated bot_group_routes
        if has_bot_mention:
            if cid in bot_route_chats:
                continue
            matched.append((r, "owner_ai_summon", "用户在群里主动@机器人执行"))
            continue

        if _is_outgoing_ai_summon(r, bot_mention_names=bot_mentions):
            matched.append((r, "owner_ai_summon", "用户在飞书主动点名AI执行"))
            continue

        # Follow-up by owner inside an AI/bot-active group topic (without needing @mention again)
        ctype = int(r["chat_type"] or 0)
        if ctype in (2, 3) and cid not in bot_route_chats:
            clean = _POST_TAG_RE.sub(" ", content).strip()
            if mtype_name == "TEXT" and decision_gate.EMOJI_ONLY_RE.match(content):
                continue
            if not has_media and clean and decision_gate._SHORT_ACK_RE.match(clean):
                continue
            if clean and decision_gate._BOT_PROBE_RE.search(clean):
                continue
            if decision_gate.is_addressed_to_other_human(content, bot_mentions):
                continue
            topic_info = decision_gate.is_ai_or_bot_active_topic(
                db_path,
                r,
                cfg=cfg_dict,
                bindings_file=bindings_file,
                ai_sent_ids=sent_ids,
            )
            if topic_info.get("active"):
                matched.append(
                    (
                        r,
                        "owner_ai_topic_followup",
                        f"用户在AI/机器人回复话题内继续追问({topic_info.get('source', '')})",
                    )
                )
    return matched, max_id


def _fetch_row_thread_meta(db_path: Path, row_id: int) -> Dict[str, Any]:
    if row_id <= 0 or not db_path.is_file():
        return {}
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute(
            "SELECT root_id, parent_id, position, scope FROM messages WHERE id = ? LIMIT 1",
            (int(row_id),),
        ).fetchone()
        return dict(r) if r is not None else {}
    except Exception:
        return {}
    finally:
        con.close()


def _maybe_refetch_placeholder_row(
    cfg: larkx_watch.EnvConfig,
    row: Any,
) -> Tuple[Any, Optional[Dict[str, Any]]]:
    """If a row contains Feishu's unsupported-version placeholder, attempt to refetch real text & update DB."""
    content = str(row["content"] or "")
    if not decision_gate.is_unsupported_placeholder(content):
        return row, None

    row_dict = dict(row) if not isinstance(row, dict) else dict(row)
    rid = row_dict.get("id")
    mid = str(row_dict.get("msg_id") or "")
    try:
        res = larkx_watch.refetch_unsupported_message(cfg, row_dict, update_db=True, timeout=20)
    except Exception as e:
        res = {"ok": False, "error": f"exception:{e}"}

    if res.get("ok") and res.get("content") and not decision_gate.is_unsupported_placeholder(res["content"]):
        row_dict["content"] = str(res["content"])
        if res.get("msg_type"):
            row_dict["msg_type"] = int(res["msg_type"])
        if res.get("msg_type_name"):
            row_dict["msg_type_name"] = str(res["msg_type_name"])
        _log(
            f"REFETCH_OK id={rid} msg_id={mid} source={res.get('source', '')} "
            f"type={row_dict.get('msg_type_name', '')} len={len(row_dict['content'])}"
        )
        return row_dict, {"recovered": True, "source": str(res.get("source") or "")}

    err = str(res.get("error") or "unknown")
    _log(f"WARN REFETCH_FAILED id={rid} msg_id={mid} err={err}; falling back to gate WAKE")
    return row_dict, {"recovered": False, "error": err}


def _serialize_event(row: sqlite3.Row, dec: Dict[str, Any], db_path: Path, max_chars: int = 500) -> Dict[str, Any]:
    msg_type = str(row["msg_type_name"] or row["msg_type"] or "")
    raw_content = str(row["content"] or "")
    content = raw_content
    if max_chars > 0 and len(content) > max_chars:
        content = content[:max_chars] + "…(truncated)"
    line = larkx_watch.format_event_line(row, max_chars=max_chars)
    meta = (
        f"[GATE layer={dec.get('layer', '')} cat={dec.get('category', '')} "
        f"route={dec.get('route_hint', '')} reason={dec.get('reason', '')}]"
    )
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    root_id = str(row["root_id"] or "") if "root_id" in keys else ""
    parent_id = str(row["parent_id"] or "") if "parent_id" in keys else ""
    scope = str(row["scope"] or "") if "scope" in keys else ""
    position = int(row["position"] or 0) if "position" in keys else 0
    if "root_id" not in keys:
        extra = _fetch_row_thread_meta(db_path, int(row["id"]))
        root_id = str(extra.get("root_id") or "")
        parent_id = str(extra.get("parent_id") or "")
        scope = str(extra.get("scope") or "")
        position = int(extra.get("position") or 0)

    gate_payload: Dict[str, Any] = {
        "layer": str(dec.get("layer") or ""),
        "category": str(dec.get("category") or ""),
        "route_hint": str(dec.get("route_hint") or ""),
        "reason": str(dec.get("reason") or ""),
    }
    if isinstance(dec.get("multimodal"), dict):
        mm = dec["multimodal"]
        gate_payload["multimodal"] = {
            "ok": bool(mm.get("ok")),
            "modality": str(mm.get("modality") or ""),
            "files": int(mm.get("files") or 0),
            "prep_ms": int(mm.get("prep_ms") or 0),
            "payload_bytes": int(mm.get("payload_bytes") or 0),
            "reason": str(mm.get("reason") or ""),
        }

    return {
        "id": int(row["id"]),
        "msg_id": str(row["msg_id"] or ""),
        "create_time": larkx_watch._norm_epoch_secs(row["create_time"]),
        "time": larkx_watch.format_ts(row["create_time"]),
        "chat_id": str(row["chat_id"] or ""),
        "chat_name": str(row["chat_name"] or ""),
        "chat_type": larkx_watch.CHAT_TYPE_NAMES.get(int(row["chat_type"] or 0), "UNKNOWN"),
        "sender_id": str(row["sender_id"] or "") if "sender_id" in keys else "",
        "sender_name": str(row["sender_name"] or ""),
        "direction": str(row["direction"] or "in"),
        "msg_type": msg_type,
        "has_media": larkx_watch.has_media(msg_type, raw_content),
        "root_id": root_id,
        "parent_id": parent_id,
        "position": position,
        "scope": scope,
        "anchor": str(row["anchor"] or ""),
        "content": content,
        "gate": gate_payload,
        "formatted_line": f"{line} {meta}",
    }


def _query_new_reactions(db_path: Path, after_id: int) -> Tuple[List[Dict[str, Any]], int]:
    """Scan newly stored message_reactions rows enriched with target message metadata."""
    if not db_path.is_file():
        return [], after_id
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        tbl = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='message_reactions'"
        ).fetchone()
        if tbl is None:
            return [], after_id
        rows = con.execute(
            """
            SELECT r.id, r.msg_id, r.chat_id, r.chat_name, r.chat_type,
                   r.emoji_type, r.operator_id, r.operator_name,
                   r.action, r.action_time, r.nano_time, r.source
            FROM message_reactions r
            WHERE r.id > ?
            ORDER BY r.id ASC
            """,
            (int(after_id),),
        ).fetchall()
        if not rows:
            return [], after_id

        max_id = after_id
        out: List[Dict[str, Any]] = []
        for r in rows:
            rid = int(r["id"])
            if rid > max_id:
                max_id = rid
            mid = str(r["msg_id"] or "").strip()
            item: Dict[str, Any] = {
                "id": rid,
                "msg_id": mid,
                "chat_id": str(r["chat_id"] or ""),
                "chat_name": str(r["chat_name"] or ""),
                "chat_type": int(r["chat_type"] or 0),
                "emoji_type": str(r["emoji_type"] or ""),
                "operator_id": str(r["operator_id"] or ""),
                "operator_name": str(r["operator_name"] or ""),
                "action": str(r["action"] or "add"),
                "action_time": int(r["action_time"] or 0),
                "nano_time": int(r["nano_time"] or 0),
                "source": str(r["source"] or "ws"),
                "target_msg_row_id": 0,
                "target_sender_id": "",
                "target_sender_name": "",
                "target_direction": "",
                "target_content": "",
                "target_create_time": 0,
                "root_id": "",
                "parent_id": "",
                "anchor": "",
                "scope": "chat",
                "position": 0,
            }
            if mid:
                m = con.execute(
                    """
                    SELECT id, chat_id, chat_name, chat_type, scope, anchor, root_id, parent_id,
                           position, sender_id, sender_name, direction, content, create_time
                    FROM messages
                    WHERE msg_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (mid,),
                ).fetchone()
                if m is not None:
                    item["target_msg_row_id"] = int(m["id"] or 0)
                    if not item["chat_id"]:
                        item["chat_id"] = str(m["chat_id"] or "")
                    if not item["chat_name"]:
                        item["chat_name"] = str(m["chat_name"] or "")
                    if not item["chat_type"]:
                        item["chat_type"] = int(m["chat_type"] or 0)
                    item["target_sender_id"] = str(m["sender_id"] or "")
                    item["target_sender_name"] = str(m["sender_name"] or "")
                    item["target_direction"] = str(m["direction"] or "")
                    item["target_content"] = str(m["content"] or "")
                    item["target_create_time"] = int(m["create_time"] or 0)
                    item["root_id"] = str(m["root_id"] or "")
                    item["parent_id"] = str(m["parent_id"] or "")
                    item["anchor"] = str(m["anchor"] or "")
                    item["scope"] = str(m["scope"] or "chat")
                    item["position"] = int(m["position"] or 0)
            out.append(item)
        return out, max_id
    finally:
        con.close()


def _serialize_reaction_event(r: Dict[str, Any], dec: Dict[str, Any], my_uid: str = "") -> Dict[str, Any]:
    rid = int(r["id"])
    chat_type_int = int(r.get("chat_type") or 0)
    chat_type_name = larkx_watch.CHAT_TYPE_NAMES.get(chat_type_int, "UNKNOWN")
    op_id = str(r.get("operator_id") or "")
    op_name = str(r.get("operator_name") or "") or op_id
    emoji = str(r.get("emoji_type") or "")
    action = str(r.get("action") or "add")
    act_ts = larkx_watch._norm_epoch_secs(r.get("action_time"))
    target_content = str(r.get("target_content") or "").replace("\n", " ").strip()
    target_preview = target_content[:200] + ("…" if len(target_content) > 200 else "")
    cat = str(dec.get("category") or "")
    direction = "out" if (cat == "owner_reaction_approval" or (my_uid and op_id == str(my_uid))) else "in"
    verb = "贴了表情" if action == "add" else "取消了表情"
    content = (
        f"[表情回复 {emoji}] {op_name} 对消息「{target_preview or r.get('msg_id', '')}」{verb} {emoji}"
    )
    gate_payload = {
        "layer": str(dec.get("layer") or "reaction_rule"),
        "category": cat,
        "route_hint": str(dec.get("route_hint") or ""),
        "reason": str(dec.get("reason") or ""),
    }
    ts_str = larkx_watch.format_ts(act_ts)
    where = str(r.get("chat_name") or r.get("chat_id") or "")
    formatted_line = (
        f"[react:{rid}] {ts_str} [{chat_type_name}:{where}] {op_name}: {content} "
        f"[GATE layer={gate_payload['layer']} cat={cat} reason={gate_payload['reason']}]"
    )
    return {
        "event_kind": "reaction",
        "id": 0,
        "reaction_id": rid,
        "msg_id": str(r.get("msg_id") or ""),
        "target_msg_row_id": int(r.get("target_msg_row_id") or 0),
        "time": ts_str,
        "chat_id": str(r.get("chat_id") or ""),
        "chat_name": str(r.get("chat_name") or ""),
        "chat_type": chat_type_name,
        "sender_id": op_id,
        "sender_name": op_name,
        "direction": direction,
        "msg_type": "REACTION",
        "has_media": False,
        "root_id": str(r.get("root_id") or ""),
        "parent_id": str(r.get("parent_id") or ""),
        "position": int(r.get("position") or 0),
        "scope": str(r.get("scope") or "chat"),
        "anchor": str(r.get("anchor") or ""),
        "content": content,
        "reaction": {
            "reaction_id": rid,
            "emoji_type": emoji,
            "action": action,
            "operator_id": op_id,
            "operator_name": op_name,
            "action_time": act_ts,
            "source": str(r.get("source") or "ws"),
            "target_msg_id": str(r.get("msg_id") or ""),
            "target_sender_id": str(r.get("target_sender_id") or ""),
            "target_sender_name": str(r.get("target_sender_name") or ""),
            "target_direction": str(r.get("target_direction") or ""),
            "target_content": target_content[:500],
        },
        "gate": gate_payload,
        "formatted_line": formatted_line,
    }


def _evaluate_inbound_rows_batch(
    rows: List[Any],
    cfg: larkx_watch.EnvConfig,
    gate_cfg_path: Path,
    gate_env_path: Optional[Path],
    max_workers: int = 3,
) -> List[Tuple[Any, Optional[Dict[str, Any]], Dict[str, Any]]]:
    """Evaluate inbound rows through placeholder refetch + decision gate (parallelized on bursts, preserving order)."""
    if not rows:
        return []

    def _eval_one(r: Any) -> Tuple[Any, Optional[Dict[str, Any]], Dict[str, Any]]:
        r_eff, refetch_meta = _maybe_refetch_placeholder_row(cfg, r)
        try:
            dec = decision_gate.evaluate_row(
                r_eff,
                cfg.db_path,
                config_path=gate_cfg_path,
                env_path=gate_env_path,
                larkx_cfg=cfg,
            )
        except Exception as e:
            _log(f"WARN decision_gate error on id={r_eff['id']}: {e}; fail-open WAKE")
            dec = {
                "action": "WAKE",
                "layer": "daemon",
                "category": "error_fail_open",
                "route_hint": "",
                "reason": str(e),
            }
        return r_eff, refetch_meta, dec

    if len(rows) == 1 or max_workers <= 1:
        return [_eval_one(r) for r in rows]

    workers = min(int(max_workers), len(rows))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gate-eval") as pool:
        return list(pool.map(_eval_one, rows))


def _build_lanes(
    gate_cfg: Dict[str, Any],
    default_webhook_path: Path,
    *,
    state_dir: Optional[Path] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], List[str]]:
    """Build lane definitions, chat_id -> direct lane index, and active auto-shard pool names."""
    base_state = state_dir if state_dir is not None else DEFAULT_STATE_DIR
    lanes: Dict[str, Dict[str, Any]] = {
        "main_inbox": {
            "name": "main_inbox",
            "webhook_kind": "feishu_inbox_events",
            "webhook_config_file": default_webhook_path,
            "queue_file": base_state / "inbox-queue.jsonl",
            "processed_cursor_file": base_state / "processed_cursor.json",
            "topic_sessions_file": None,
            "fallback_cooldown_secs": 120.0,
            "instant_ack": {"enabled": False},
        }
    }
    chat_to_lane: Dict[str, str] = {}
    shard_names: List[str] = []

    raw_routes = gate_cfg.get("direct_webhook_routes") or []
    if isinstance(raw_routes, list):
        for r in raw_routes:
            if not isinstance(r, dict) or not r.get("enabled", True):
                continue
            name = str(r.get("name") or "").strip()
            if not name or name == "main_inbox":
                continue
            wh_path = Path(str(r.get("webhook_config_file") or "")).expanduser()
            q_path = Path(str(r.get("queue_file") or (base_state / f"{name}-queue.jsonl"))).expanduser()
            pc_path = Path(str(r.get("processed_cursor_file") or (base_state / f"{name}-processed.json"))).expanduser()
            ts_raw = str(r.get("topic_sessions_file") or "").strip()
            ts_path = Path(ts_raw).expanduser() if ts_raw else None
            if not wh_path.is_file():
                _log(f"WARN direct_webhook_route({name}) webhook file missing ({wh_path}); falling back")
                continue
            lanes[name] = {
                "name": name,
                "webhook_kind": str(r.get("webhook_kind") or f"{name}_events"),
                "webhook_config_file": wh_path,
                "queue_file": q_path,
                "processed_cursor_file": pc_path,
                "topic_sessions_file": ts_path,
                "fallback_cooldown_secs": float(r.get("fallback_cooldown_secs") or 120.0),
                "instant_ack": r.get("instant_ack") if isinstance(r.get("instant_ack"), dict) else {"enabled": False},
            }
            for cid in (r.get("chat_ids") or []):
                cs = str(cid).strip()
                if cs:
                    chat_to_lane[cs] = name

    pool = gate_cfg.get("auto_shard_pool") or {}
    if isinstance(pool, dict) and pool.get("enabled"):
        pool_cooldown = float(pool.get("fallback_cooldown_secs") or 120.0)
        pool_ack = pool.get("auto_instant_ack") if isinstance(pool.get("auto_instant_ack"), dict) else {"enabled": False}
        for sh in (pool.get("shards") or []):
            if not isinstance(sh, dict) or not sh.get("enabled", True):
                continue
            name = str(sh.get("name") or "").strip()
            wh_path = Path(str(sh.get("webhook_config_file") or "")).expanduser()
            if not name or not wh_path.is_file():
                continue
            q_path = Path(str(sh.get("queue_file") or (base_state / f"{name}-queue.jsonl"))).expanduser()
            pc_path = Path(str(sh.get("processed_cursor_file") or (base_state / f"{name}-processed.json"))).expanduser()
            lanes[name] = {
                "name": name,
                "webhook_kind": str(sh.get("webhook_kind") or f"feishu_{name.replace('-', '_')}"),
                "webhook_config_file": wh_path,
                "queue_file": q_path,
                "processed_cursor_file": pc_path,
                "topic_sessions_file": base_state / "auto-bindings.json",
                "fallback_cooldown_secs": float(sh.get("fallback_cooldown_secs") or pool_cooldown),
                "instant_ack": pool_ack,
            }
            shard_names.append(name)

    return lanes, chat_to_lane, shard_names


def _select_lane_for_event(
    ev: Dict[str, Any],
    lanes: Dict[str, Dict[str, Any]],
    chat_to_lane: Dict[str, str],
    shard_names: List[str],
) -> str:
    cid = str(ev.get("chat_id") or "")
    if cid in chat_to_lane and chat_to_lane[cid] in lanes:
        return chat_to_lane[cid]
    if shard_names:
        ctype = str(ev.get("chat_type") or "").upper()
        topic_key = str(ev.get("root_id") or ev.get("anchor") or ev.get("msg_id") or "")
        shard_key = f"{cid}:{topic_key}" if (ctype in ("GROUP", "TOPIC") and topic_key) else cid
        digest = int(hashlib.blake2b(shard_key.encode("utf-8"), digest_size=4).hexdigest(), 16)
        return shard_names[digest % len(shard_names)]
    return "main_inbox"


def _maybe_dispatch_instant_ack(lane: Dict[str, Any], ev: Dict[str, Any]) -> bool:
    """Optionally send a non-blocking 1s instant ACK via feishu_reply.py for new inbound questions."""
    if str(ev.get("event_kind") or "message") == "reaction":
        return False
    ack_cfg = lane.get("instant_ack") or {}
    if not ack_cfg.get("enabled"):
        return False
    if ev.get("direction") != "in":
        return False
    gate = ev.get("gate") or {}
    if gate.get("category") in ("owner_ai_summon", "owner_ai_topic_followup", "system_alert"):
        return False
    msg_id = str(ev.get("msg_id") or "").strip()
    chat_id = str(ev.get("chat_id") or "").strip()
    if not msg_id or not chat_id or not FEISHU_REPLY_PY.is_file():
        return False

    allowed_chats = {str(x) for x in (ack_cfg.get("chat_ids") or []) if x}
    if allowed_chats and chat_id not in allowed_chats:
        return False

    only_new_topic = bool(ack_cfg.get("only_new_topic", True))
    if only_new_topic:
        root_id = str(ev.get("root_id") or "").strip()
        anchor = str(ev.get("anchor") or "").strip()
        if (root_id and root_id != msg_id) or (anchor and anchor != msg_id) or int(ev.get("position") or 0) == -3:
            return False
        ts_path: Optional[Path] = lane.get("topic_sessions_file")
        if ts_path and ts_path.is_file():
            ts_data = _load_json(ts_path) or {}
            topics = ts_data.get("topics") or ts_data.get("bindings") or {}
            if isinstance(topics, dict):
                if msg_id in topics or f"topic:{chat_id}:{msg_id}" in topics or (root_id and (root_id in topics or f"topic:{chat_id}:{root_id}" in topics)):
                    return False

    ack_text = str(ack_cfg.get("text") or "收到，我马上看下，稍后在这个话题里同步~")

    def _worker() -> None:
        t0 = time.time()
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(FEISHU_REPLY_PY),
                    "--chat-id",
                    chat_id,
                    "--reply-to",
                    msg_id,
                    "--kind",
                    "instant_ack",
                    "--source-thread",
                    f"daemon:{lane['name']}",
                    "--text",
                    ack_text,
                    "--execute",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=platform_compat.utf8_env(),
                timeout=30,
                **platform_compat.subprocess_hidden_kwargs(),
            )
            elapsed = time.time() - t0
            if proc.returncode == 0:
                _log(f"INSTANT_ACK_OK lane={lane['name']} id={ev.get('id')} msg_id={msg_id} elapsed={elapsed:.1f}s")
            elif proc.returncode == 2:
                _log(f"INSTANT_ACK_GUARDED lane={lane['name']} id={ev.get('id')} (live_chat_guard blocked)")
            else:
                err = (proc.stderr or proc.stdout or "").strip()[:200]
                _log(f"WARN INSTANT_ACK_FAIL lane={lane['name']} id={ev.get('id')} rc={proc.returncode} err={err!r}")
        except Exception as e:
            _log(f"WARN INSTANT_ACK_ERR lane={lane['name']} id={ev.get('id')} err={e}")

    threading.Thread(target=_worker, name=f"ack-{lane['name']}-{ev.get('id')}", daemon=True).start()
    return True


def _flush_lane_wakeups(
    lanes: Dict[str, Dict[str, Any]],
    push_state: Dict[str, Dict[str, Any]],
    push_state_path: Path,
    now: float,
) -> None:
    """3-cursor zero-race wakeup scheduler across all lanes (supports both message & reaction cursors)."""
    dirty = False
    for lane_name, lane in lanes.items():
        st = push_state.get(lane_name)
        if not isinstance(st, dict):
            continue
        latest_queued_id = int(st.get("latest_queued_id") or 0)
        latest_queued_react_id = int(st.get("latest_queued_reaction_id") or 0)
        if latest_queued_id <= 0 and latest_queued_react_id <= 0:
            continue

        processed_id, processed_react_id = _read_processed_cursors(lane["processed_cursor_file"])
        msg_pending = latest_queued_id > processed_id
        react_pending = latest_queued_react_id > processed_react_id
        if not msg_pending and not react_pending:
            # Caught up cleanly
            if int(st.get("last_pushed_id") or 0) < processed_id:
                st["last_pushed_id"] = processed_id
                dirty = True
            if int(st.get("last_pushed_reaction_id") or 0) < processed_react_id:
                st["last_pushed_reaction_id"] = processed_react_id
                dirty = True
            continue

        last_pushed_id = int(st.get("last_pushed_id") or 0)
        last_pushed_react_id = int(st.get("last_pushed_reaction_id") or 0)
        last_push_ts = float(st.get("last_push_ts") or 0.0)
        next_retry_ts = float(st.get("next_retry_ts") or 0.0)
        cooldown = float(lane.get("fallback_cooldown_secs") or 120.0)

        if now < next_retry_ts:
            continue

        ready_for_next = (processed_id >= last_pushed_id) and (processed_react_id >= last_pushed_react_id)
        cooldown_expired = (now - last_push_ts) >= cooldown

        if not ready_for_next and not cooldown_expired:
            last_coalesced_id = int(st.get("last_coalesced_logged_id") or 0)
            last_coalesced_react_id = int(st.get("last_coalesced_logged_reaction_id") or 0)
            if latest_queued_id > last_coalesced_id or latest_queued_react_id > last_coalesced_react_id:
                _log(
                    f"WAKE_COALESCED lane={lane_name} queued={latest_queued_id} react_queued={latest_queued_react_id} "
                    f"(in_flight pushed={last_pushed_id}/{last_pushed_react_id} processed={processed_id}/{processed_react_id})"
                )
                st["last_coalesced_logged_id"] = latest_queued_id
                st["last_coalesced_logged_reaction_id"] = latest_queued_react_id
                dirty = True
            continue

        webhook_cfg = _load_json(lane["webhook_config_file"])
        if not webhook_cfg:
            _log(f"ERROR webhook config missing/invalid for lane={lane_name} at {lane['webhook_config_file']}")
            st["next_retry_ts"] = now + 15.0
            dirty = True
            continue

        reason = "ready" if ready_for_next else "cooldown_fallback"
        ev_id_parts = [lane_name]
        if msg_pending:
            ev_id_parts.append(f"m{processed_id + 1}-{latest_queued_id}")
        if react_pending:
            ev_id_parts.append(f"r{processed_react_id + 1}-{latest_queued_react_id}")
        wakeup_payload = {
            "kind": lane["webhook_kind"],
            "lane": lane_name,
            "event_id": "-".join(ev_id_parts),
            "daemon_ts": datetime.now().isoformat(timespec="seconds"),
            "processed_id": processed_id,
            "latest_queued_id": latest_queued_id,
            "processed_reaction_id": processed_react_id,
            "latest_queued_reaction_id": latest_queued_react_id,
            "reason": reason,
        }
        ok, status, resp_text = _post_webhook(webhook_cfg, wakeup_payload)
        if ok:
            st["last_pushed_id"] = max(last_pushed_id, latest_queued_id)
            st["last_pushed_reaction_id"] = max(last_pushed_react_id, latest_queued_react_id)
            st["last_push_ts"] = now
            st["fail_count"] = 0
            st["next_retry_ts"] = 0.0
            st["last_coalesced_logged_id"] = latest_queued_id
            st["last_coalesced_logged_reaction_id"] = latest_queued_react_id
            dirty = True
            _log(
                f"WAKE_DELIVERED lane={lane_name} reason={reason} "
                f"range=m:{processed_id + 1 if msg_pending else processed_id}..{latest_queued_id},"
                f"r:{processed_react_id + 1 if react_pending else processed_react_id}..{latest_queued_react_id} "
                f"status={status} resp={resp_text}"
            )
        else:
            fails = int(st.get("fail_count") or 0) + 1
            backoff = min(30.0, 2.0 * (2 ** min(fails - 1, 4)))
            st["fail_count"] = fails
            st["next_retry_ts"] = now + backoff
            dirty = True
            _log(
                f"WARN WAKE_FAILED lane={lane_name} attempt={fails} status={status} "
                f"err={resp_text!r}; retry in {backoff:.0f}s"
            )

    if dirty:
        _save_json_atomic(push_state_path, push_state)


def _resolve_daemon_paths(args: argparse.Namespace) -> Dict[str, Path]:
    """Resolve all daemon state, lock, config, cursor, queue, and log paths honoring `--state-dir`."""
    explicit_state = getattr(args, "state_dir", None)
    state_dir = Path(explicit_state).expanduser().resolve() if explicit_state else DEFAULT_STATE_DIR
    webhook_cfg = (
        Path(args.webhook_config).expanduser().resolve()
        if getattr(args, "webhook_config", None)
        else (state_dir / "webhook.json")
    )
    cursor_file = (
        Path(args.cursor_file).expanduser().resolve()
        if getattr(args, "cursor_file", None)
        else (state_dir / "cursor.json")
    )
    if getattr(args, "gate_config", None):
        gate_cfg = Path(args.gate_config).expanduser().resolve()
    elif explicit_state:
        gate_cfg = state_dir / "config.json"
    else:
        gate_cfg = DEFAULT_GATE_CONFIG
    return {
        "state_dir": state_dir,
        "lock_file": state_dir / "daemon.lock",
        "webhook_config": webhook_cfg,
        "cursor_file": cursor_file,
        "gate_config": gate_cfg,
        "queue_file": state_dir / "inbox-queue.jsonl",
        "processed_cursor": state_dir / "processed_cursor.json",
        "push_state_file": state_dir / "lane-push-state.json",
        "reaction_cursor_file": state_dir / "reaction-cursor.json",
        "backfill_state_file": state_dir / "backfill-state.json",
        "default_log_file": state_dir / "daemon.log",
    }


def main() -> int:
    platform_compat.ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Persistent Multi-Lane Feishu inbox daemon")
    parser.add_argument("--state-dir", default=None, help="Override state directory for lock/cursor/queue/logs")
    parser.add_argument("--webhook-config", default=None)
    parser.add_argument("--cursor-file", default=None)
    parser.add_argument("--gate-config", default=None)
    parser.add_argument("--gate-env", default=None)
    parser.add_argument("--mention-name", action="append", default=[])
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--debounce-secs", type=float, default=4.0)
    parser.add_argument("--max-batch-wait-secs", type=float, default=12.0)
    parser.add_argument("--listener-check-interval", type=float, default=30.0)
    parser.add_argument("--max-chars", type=int, default=4000)
    parser.add_argument("--log-file", default=None, help="Optional UTF-8 log file (auto-used under pythonw.exe)")
    args = parser.parse_args()

    paths = _resolve_daemon_paths(args)
    state_dir = paths["state_dir"]
    state_dir.mkdir(parents=True, exist_ok=True)
    if args.state_dir:
        os.environ["FEISHU_AVATAR_STATE_DIR"] = str(state_dir)

    platform_compat.register_shutdown_signals(_handle_signal)

    with contextlib.ExitStack() as stack:
        # When invoked via --log-file or windowless pythonw.exe (where sys.stdout is None),
        # redirect stdout/stderr to a durable UTF-8 log file so zero logs or tracebacks are lost.
        log_file_arg = args.log_file
        if not log_file_arg and (sys.stdout is None or sys.stderr is None):
            gate_cfg_boot = _load_json(paths["gate_config"]) or {}
            cfg_log = ((gate_cfg_boot.get("listener") or {}).get("log_file")) if isinstance(gate_cfg_boot, dict) else None
            log_file_arg = str(cfg_log) if cfg_log else str(paths["default_log_file"])
        if log_file_arg:
            log_dest = Path(log_file_arg).expanduser()
            log_dest.parent.mkdir(parents=True, exist_ok=True)
            log_fh = stack.enter_context(open(log_dest, "a", encoding="utf-8", buffering=1))
            orig_out, orig_err = sys.stdout, sys.stderr
            sys.stdout = log_fh
            sys.stderr = log_fh

            def _restore_stdio() -> None:
                sys.stdout = orig_out
                sys.stderr = orig_err

            stack.callback(_restore_stdio)

        try:
            lock_fh = stack.enter_context(open(paths["lock_file"], "a+", encoding="utf-8"))
            try:
                stack.enter_context(platform_compat.file_lock(lock_fh, exclusive=True, non_blocking=True))
            except BlockingIOError:
                _log("Another feishu_inbox_daemon instance is already running; exiting.")
                return 0
            try:
                lock_fh.seek(0)
                lock_fh.truncate()
                lock_fh.write(f"{os.getpid()}\n")
                lock_fh.flush()
            except OSError:
                pass
            return _run_daemon_loop(args, paths=paths)
        except Exception:
            _log("FATAL unhandled exception in feishu_inbox_daemon:")
            traceback.print_exc()
            for stream in (sys.stderr, sys.stdout):
                if stream is not None:
                    try:
                        stream.flush()
                    except Exception:
                        pass
            return 1


def _resolve_mention_names(
    cli_mentions: Optional[List[str]],
    gate_cfg: Optional[Dict[str, Any]],
) -> List[str]:
    """Resolve active @mention names: CLI flags override config.json listener.mention_names."""
    explicit = larkx_watch._parse_csv_arg(cli_mentions)
    if explicit:
        return explicit
    listener = (gate_cfg.get("listener") if isinstance(gate_cfg, dict) else None) or {}
    if isinstance(listener, dict):
        raw = listener.get("mention_names")
        names: List[str] = []
        if isinstance(raw, str):
            names = larkx_watch._parse_csv_arg([raw])
        elif isinstance(raw, list):
            for item in raw:
                s = str(item or "").strip()
                if s and s not in names:
                    names.append(s)
        if names:
            return names
        owner_name = str(listener.get("owner_name") or "").strip()
        if owner_name and owner_name != "YourName":
            return [owner_name]
    return list(DEFAULT_MENTION_NAMES)


def _filter_events_for_flush(
    raw_evs: List[Dict[str, Any]],
    *,
    lane_name: str,
    cfg: larkx_watch.EnvConfig,
    gate_cfg_live: Dict[str, Any],
    bot_info: Dict[str, Any],
    flush_ai_sent_ids: set,
    lcg_enabled: bool,
    lcg_window_secs: int,
    lcg_only_after: bool = True,
    log_fn: Any = None,
) -> List[Dict[str, Any]]:
    """Re-check self-echo and live_chat_guard right before flushing a debounced lane batch."""
    log = log_fn or _log
    owner_cmd_chats = router_state._owner_command_chat_ids(gate_cfg_live) | set(_OWNER_COMMAND_CHAT_IDS)
    evs: List[Dict[str, Any]] = []
    for ev in raw_evs:
        ev_kind = str(ev.get("event_kind") or "message").strip().lower()
        ev_mid = str(ev.get("msg_id") or "").strip()
        ev_dir = str(ev.get("direction") or "").lower()
        ev_sid = str(ev.get("sender_id") or "").strip()
        ev_sname = str(ev.get("sender_name") or "").strip()
        if ev_kind != "reaction" and ev_dir == "out" and (ev_sname == "我" or (ev_mid and ev_mid in flush_ai_sent_ids)):
            log(
                f"IGNORED_ON_FLUSH lane={lane_name} id={ev.get('id')} "
                f"chat={ev.get('chat_id')}({ev.get('chat_name')}) reason=ai_self_echo"
            )
            continue
        if ev_sid in bot_info["bot_numeric_ids"] or ev_sname in bot_info["bot_names"]:
            log(
                f"IGNORED_ON_FLUSH lane={lane_name} id={ev.get('id') or ev.get('reaction_id')} "
                f"chat={ev.get('chat_id')}({ev.get('chat_name')}) reason=bot_self_echo"
            )
            continue
        if lcg_enabled:
            lcg = router_state.check_event_live_chat_guard(
                cfg,
                ev,
                live_guard_secs=lcg_window_secs,
                owner_command_chat_ids=owner_cmd_chats,
                only_block_after_message=lcg_only_after,
            )
            if lcg.get("blocked"):
                log(
                    f"IGNORED_ON_FLUSH lane={lane_name} id={ev.get('id') or ev.get('reaction_id')} "
                    f"chat={ev.get('chat_id')}({ev.get('chat_name')}) "
                    f"sender={ev.get('sender_name')} reason=live_chat_guard({lcg.get('reason', '')})"
                )
                continue
        evs.append(ev)
    return evs


def _run_daemon_loop(args: argparse.Namespace, paths: Optional[Dict[str, Path]] = None) -> int:
    eff_paths = paths if paths is not None else _resolve_daemon_paths(args)
    state_dir = eff_paths["state_dir"]
    webhook_cfg_path = eff_paths["webhook_config"]
    cursor_path = eff_paths["cursor_file"]
    gate_cfg_path = eff_paths["gate_config"]
    push_state_path = eff_paths["push_state_file"]
    reaction_cursor_path = eff_paths["reaction_cursor_file"]
    backfill_state_path = eff_paths["backfill_state_file"]
    queue_file = eff_paths["queue_file"]
    gate_env_path = Path(args.gate_env).expanduser().resolve() if args.gate_env else None
    gate_cfg_init = _load_json(gate_cfg_path) or {}
    cli_mention_names = larkx_watch._parse_csv_arg(args.mention_name)
    mention_names = _resolve_mention_names(cli_mention_names, gate_cfg_init)

    cfg = larkx_watch.EnvConfig()
    my_uid = cfg.my_user_id()

    _log(
        f"Starting feishu_inbox_daemon v2 (multi-lane) pid={os.getpid()} state_dir={state_dir} db={cfg.db_path} "
        f"cursor={cursor_path} gate_cfg={gate_cfg_path} mentions={mention_names}"
    )

    listener_health_state: Dict[str, Any] = {}
    last_alert_ts = 0.0
    last_alert_ts, _ = _ensure_receive_only_listener(
        last_alert_ts,
        webhook_cfg_path,
        cfg=cfg,
        gate_cfg=gate_cfg_init,
        health_state=listener_health_state,
        queue_file=queue_file,
    )
    last_listener_check = time.time()

    while not cfg.db_path.is_file() and not _STOP_REQUESTED:
        _log(f"Waiting for messages.db at {cfg.db_path}...")
        time.sleep(3)
    if _STOP_REQUESTED:
        return 0

    last_id = _init_cursor(cursor_path, DEFAULT_LEGACY_CURSOR, cfg.db_path)
    scan_cursor = last_id
    last_reaction_id = _init_reaction_cursor(reaction_cursor_path, cfg.db_path)
    reaction_scan_cursor = last_reaction_id

    push_state: Dict[str, Dict[str, Any]] = _load_json(push_state_path) or {}
    # Per-lane short debounce buffers: lane_name -> {"events": [...], "first_ts": float, "last_ts": float}
    pending_by_lane: Dict[str, Dict[str, Any]] = {}

    debounce_secs = max(0.0, float(args.debounce_secs))
    max_batch_wait_secs = max(debounce_secs, float(args.max_batch_wait_secs))
    backfill_runner = IncrementalBackfillRunner(state_file=backfill_state_path, log_fn=_log)
    backfill_runner.schedule_soon(delay_secs=15.0)
    reaction_backfill_runner = ReactionBackfillRunner(log_fn=_log)
    reaction_backfill_runner.schedule_soon(delay_secs=25.0)

    lanes_init, chat_to_lane_init, shard_names_init = _build_lanes(
        gate_cfg_init, webhook_cfg_path, state_dir=state_dir
    )
    bf_init = backfill_runner._effective_cfg(gate_cfg_init)
    rw_init = decision_gate.get_reaction_watch_config(gate_cfg_init)
    _log(
        f"Daemon v4 active from cursor last_id={last_id} reaction_cursor={last_reaction_id} shards={shard_names_init} "
        f"direct_chats={chat_to_lane_init} debounce={debounce_secs}s max_batch_wait={max_batch_wait_secs}s "
        f"incremental_backfill={'enabled' if bf_init.get('enabled') else 'disabled'}({bf_init.get('interval_secs')}s) "
        f"reaction_watch={'enabled' if rw_init.get('enabled') else 'disabled'}"
        f"(fallback={'on' if (rw_init.get('fallback_poll') or {}).get('enabled') else 'off'}:{(rw_init.get('fallback_poll') or {}).get('interval_secs')}s)"
    )

    while not _STOP_REQUESTED:
        now = time.time()
        gate_cfg_live = _load_json(gate_cfg_path) or {}
        if now - last_listener_check >= max(5.0, float(args.listener_check_interval)):
            last_alert_ts, listener_restarted = _ensure_receive_only_listener(
                last_alert_ts,
                webhook_cfg_path,
                cfg=cfg,
                gate_cfg=gate_cfg_live,
                health_state=listener_health_state,
                queue_file=queue_file,
            )
            last_listener_check = now
            if listener_restarted:
                backfill_runner.schedule_soon(delay_secs=3.0)
                reaction_backfill_runner.schedule_soon(delay_secs=8.0)

        backfill_runner.maybe_trigger(now, cfg, gate_cfg_live)
        reaction_backfill_runner.maybe_trigger(now, cfg, gate_cfg_live)

        lanes, chat_to_lane, shard_names = _build_lanes(
            gate_cfg_live, webhook_cfg_path, state_dir=state_dir
        )

        live_mention_names = _resolve_mention_names(cli_mention_names, gate_cfg_live)
        if live_mention_names != mention_names:
            mention_names = live_mention_names
            _log(f"Reloaded listener.mention_names={mention_names}")
        listener_live = (gate_cfg_live.get("listener") if isinstance(gate_cfg_live, dict) else None) or {}
        include_at_all_live = bool(listener_live.get("include_at_all", False)) if isinstance(listener_live, dict) else False
        owner_cmd_chats_live = router_state._owner_command_chat_ids(gate_cfg_live) | set(_OWNER_COMMAND_CHAT_IDS)

        bot_info = decision_gate.get_bot_identity(gate_cfg_live)
        ai_sent_ids_now = larkx_watch._load_ai_sent_ids()
        try:
            rows, max_seen_id = larkx_watch._query_new_rows(
                cfg.db_path,
                scan_cursor,
                chat_ids=[],
                direction="in",
                my_uid=my_uid,
                inbox=True,
                mention_names=mention_names,
                include_at_all=include_at_all_live,
                ignore_chat_ids=list(owner_cmd_chats_live),
                ignore_sender_ids=list(bot_info["bot_numeric_ids"]),
                ignore_sender_names=list(bot_info["bot_names"]),
                bot_mention_names=bot_info["bot_mention_names"],
                bot_mention_exclude_chat_ids=list(bot_info["bot_route_chat_ids"]),
                include_topic_followups=True,
                topic_followup_checker=lambda r: decision_gate.is_ai_or_bot_active_topic(
                    cfg.db_path,
                    r,
                    cfg=gate_cfg_live,
                    ai_sent_ids=ai_sent_ids_now,
                ).get("active", False),
            )
            out_summons, out_max_id = _query_outgoing_ai_summons(
                cfg.db_path,
                scan_cursor,
                gate_cfg=gate_cfg_live,
                ai_sent_ids=ai_sent_ids_now,
            )
            if out_max_id > max_seen_id:
                max_seen_id = out_max_id
            new_reactions, max_seen_reaction_id = _query_new_reactions(cfg.db_path, reaction_scan_cursor)
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                time.sleep(0.5)
                continue
            _log(f"WARN sqlite operational error: {e}")
            time.sleep(2.0)
            continue
        except Exception as e:
            _log(f"WARN query error: {e}")
            time.sleep(2.0)
            continue

        if max_seen_id > scan_cursor:
            scan_cursor = max_seen_id
        if max_seen_reaction_id > reaction_scan_cursor:
            reaction_scan_cursor = max_seen_reaction_id

        def _enqueue_event(ev: Dict[str, Any]) -> None:
            lane_name = _select_lane_for_event(ev, lanes, chat_to_lane, shard_names)
            lane = lanes[lane_name]
            if _maybe_dispatch_instant_ack(lane, ev):
                ev["instant_ack_dispatched"] = True
            buf = pending_by_lane.get(lane_name)
            ts_now = time.time()
            if buf is None:
                pending_by_lane[lane_name] = {"events": [ev], "first_ts": ts_now, "last_ts": ts_now}
            else:
                buf["events"].append(ev)
                buf["last_ts"] = ts_now

        if out_summons:
            for r, out_cat, out_reason in out_summons:
                dec = {
                    "action": "WAKE",
                    "layer": "rule",
                    "category": out_cat,
                    "route_hint": "",
                    "reason": out_reason,
                }
                tag = "OWNER_TOPIC_FOLLOWUP" if out_cat == "owner_ai_topic_followup" else "OWNER_SUMMON"
                _log(
                    f"{tag} id={r['id']} chat={r['chat_id']}({r['chat_name']}) "
                    f"sender={r['sender_name']} content={str(r['content'] or '')[:80]}"
                )
                _enqueue_event(_serialize_event(r, dec, cfg.db_path, max_chars=args.max_chars))

        perms_live = gate_cfg_live.get("permissions") if isinstance(gate_cfg_live, dict) else {}
        lcg_cfg = (perms_live or {}).get("live_chat_guard") if isinstance(perms_live, dict) else {}
        lcg_enabled = bool((lcg_cfg or {}).get("enabled", True))
        lcg_window_secs = int((lcg_cfg or {}).get("window_secs") or 180)
        lcg_only_after = bool((lcg_cfg or {}).get("only_block_after_message", True))

        if rows:
            eval_results = _evaluate_inbound_rows_batch(
                rows,
                cfg=cfg,
                gate_cfg_path=gate_cfg_path,
                gate_env_path=gate_env_path,
                max_workers=3,
            )
            for r_eff, refetch_meta, dec in eval_results:
                mm_info = dec.get("multimodal") if isinstance(dec.get("multimodal"), dict) else None
                if mm_info is not None:
                    _log(
                        f"GATE_MM id={r_eff['id']} chat={r_eff['chat_id']}({r_eff['chat_name']}) "
                        f"modality={mm_info.get('modality', '')} ok={mm_info.get('ok')} "
                        f"files={mm_info.get('files', 0)} bytes={mm_info.get('payload_bytes', 0)} "
                        f"prep_ms={mm_info.get('prep_ms', 0)} action={dec.get('action', '')} "
                        f"reason={dec.get('reason', '')}"
                    )
                if dec.get("action") == "IGNORE":
                    _log(
                        f"IGNORED id={r_eff['id']} chat={r_eff['chat_id']}({r_eff['chat_name']}) "
                        f"sender={r_eff['sender_name']} reason={dec.get('reason', '')}"
                    )
                    continue

                ev = _serialize_event(r_eff, dec, cfg.db_path, max_chars=args.max_chars)
                if refetch_meta is not None:
                    if refetch_meta.get("recovered"):
                        ev["refetch_source"] = refetch_meta.get("source", "")
                    else:
                        ev["unsupported_placeholder"] = True
                        ev["refetch_error"] = refetch_meta.get("error", "")
                        ev["content"] = (
                            f"{ev['content']}\n"
                            "[系统提示：该消息为飞书客户端版本不支持查看的占位文本且自动补拉原文失败，"
                            "已跳过门控直接放行，请提醒主人核查原消息]"
                        )
                if lcg_enabled:
                    lcg = router_state.check_event_live_chat_guard(
                        cfg,
                        ev,
                        live_guard_secs=lcg_window_secs,
                        owner_command_chat_ids=owner_cmd_chats_live,
                        only_block_after_message=lcg_only_after,
                    )
                    if lcg.get("blocked"):
                        _log(
                            f"IGNORED id={r_eff['id']} chat={r_eff['chat_id']}({r_eff['chat_name']}) "
                            f"sender={r_eff['sender_name']} reason=live_chat_guard({lcg.get('reason', '')})"
                        )
                        continue
                _enqueue_event(ev)

        if new_reactions:
            for r_react in new_reactions:
                try:
                    rdec = decision_gate.evaluate_reaction_row(
                        r_react,
                        cfg.db_path,
                        cfg=gate_cfg_live,
                        my_uid=my_uid,
                        ai_sent_ids=ai_sent_ids_now,
                    )
                except Exception as e:
                    _log(f"WARN reaction_gate error on react_id={r_react.get('id')}: {e}")
                    continue
                if rdec.get("action") == "IGNORE":
                    _log(
                        f"REACTION_IGNORED react_id={r_react['id']} chat={r_react['chat_id']}({r_react['chat_name']}) "
                        f"op={r_react['operator_name'] or r_react['operator_id']} emoji={r_react['emoji_type']} "
                        f"reason={rdec.get('reason', '')}"
                    )
                    continue
                rev = _serialize_reaction_event(r_react, rdec, my_uid=my_uid)
                if lcg_enabled:
                    lcg = router_state.check_event_live_chat_guard(
                        cfg,
                        rev,
                        live_guard_secs=lcg_window_secs,
                        owner_command_chat_ids=owner_cmd_chats_live,
                        only_block_after_message=lcg_only_after,
                    )
                    if lcg.get("blocked"):
                        _log(
                            f"REACTION_IGNORED react_id={r_react['id']} chat={r_react['chat_id']}({r_react['chat_name']}) "
                            f"op={r_react['operator_name'] or r_react['operator_id']} emoji={r_react['emoji_type']} "
                            f"reason=live_chat_guard({lcg.get('reason', '')})"
                        )
                        continue
                _log(
                    f"REACTION_WAKE react_id={r_react['id']} cat={rdec.get('category', '')} "
                    f"chat={r_react['chat_id']}({r_react['chat_name']}) "
                    f"op={r_react['operator_name'] or r_react['operator_id']} emoji={r_react['emoji_type']} "
                    f"msg={r_react['msg_id']}"
                )
                _enqueue_event(rev)

        # Flush any lane whose short debounce window has elapsed into its durable JSONL queue
        now = time.time()
        flushed_any_lane = False
        for lane_name in list(pending_by_lane.keys()):
            buf = pending_by_lane[lane_name]
            quiet_elapsed = now - float(buf["last_ts"])
            total_elapsed = now - float(buf["first_ts"])
            if quiet_elapsed < debounce_secs and total_elapsed < max_batch_wait_secs:
                continue

            raw_evs = buf["events"]
            del pending_by_lane[lane_name]

            # Re-check live_chat_guard and ai_sent_ids right before flushing to catch manual owner replies
            # or late-recorded AI sent IDs that occurred during the debounce window (4-12s).
            flush_ai_sent_ids = larkx_watch._load_ai_sent_ids()
            evs = _filter_events_for_flush(
                raw_evs,
                lane_name=lane_name,
                cfg=cfg,
                gate_cfg_live=gate_cfg_live,
                bot_info=bot_info,
                flush_ai_sent_ids=flush_ai_sent_ids,
                lcg_enabled=lcg_enabled,
                lcg_window_secs=lcg_window_secs,
                lcg_only_after=lcg_only_after,
            )

            if not evs:
                continue

            lane = lanes.get(lane_name) or lanes["main_inbox"]
            msg_ids = [int(e["id"]) for e in evs if str(e.get("event_kind") or "message") != "reaction" and int(e.get("id") or 0) > 0]
            react_ids = [int(e["reaction_id"]) for e in evs if str(e.get("event_kind") or "message") == "reaction" and int(e.get("reaction_id") or 0) > 0]
            id_parts = [lane["name"]]
            if msg_ids:
                id_parts.append(f"{min(msg_ids)}-{max(msg_ids)}")
            if react_ids:
                id_parts.append(f"r{min(react_ids)}-{max(react_ids)}")
            payload = {
                "kind": lane["webhook_kind"],
                "lane": lane["name"],
                "event_id": "-".join(id_parts),
                "daemon_ts": datetime.now().isoformat(timespec="seconds"),
                "count": len(evs),
                "events": evs,
            }
            _append_queue(lane["queue_file"], payload)
            st = push_state.setdefault(
                lane["name"],
                {
                    "latest_queued_id": 0,
                    "last_pushed_id": 0,
                    "latest_queued_reaction_id": 0,
                    "last_pushed_reaction_id": 0,
                    "last_push_ts": 0.0,
                },
            )
            if msg_ids:
                st["latest_queued_id"] = max(int(st.get("latest_queued_id") or 0), max(msg_ids))
            if react_ids:
                st["latest_queued_reaction_id"] = max(int(st.get("latest_queued_reaction_id") or 0), max(react_ids))
            _log(
                f"QUEUED lane={lane['name']} event_id={payload['event_id']} count={len(evs)} "
                f"chats={sorted({e['chat_name'] or e['chat_id'] for e in evs})}"
            )
            flushed_any_lane = True

        if flushed_any_lane:
            _save_json_atomic(push_state_path, push_state)

        # Advance global messages.db scan cursors whenever no events are still sitting in RAM buffers
        if not pending_by_lane:
            if scan_cursor > last_id:
                last_id = scan_cursor
                _save_cursor(cursor_path, last_id, mirror_path=DEFAULT_LEGACY_CURSOR)
            if reaction_scan_cursor > last_reaction_id:
                last_reaction_id = reaction_scan_cursor
                _save_reaction_cursor(reaction_cursor_path, last_reaction_id)

        # Run 3-cursor wakeup scheduler across all lanes on EVERY tick (zero lost wakeups!)
        _flush_lane_wakeups(lanes, push_state, push_state_path, time.time())

        sleep_secs = min(1.0, max(0.5, float(args.interval))) if pending_by_lane else max(0.5, float(args.interval))
        time.sleep(sleep_secs)

    _log("feishu_inbox_daemon v2 stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
