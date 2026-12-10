#!/usr/bin/env python3
"""Deterministic CLI helper for the larkagentx-watch skill.

Wraps the local LarkAgentX installation (receive-only `lark listen` + SQLite
`messages.db` + media download + send) without CWD/PYTHONPATH pitfalls.
"""

import argparse
import hashlib
import json
import mimetypes
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import avatar_paths  # noqa: E402
import platform_compat  # noqa: E402

DEFAULT_LARKX_DIR = avatar_paths.get_larkx_dir()

CHAT_TYPE_NAMES = {0: "UNKNOWN", 1: "P2P", 2: "GROUP", 3: "TOPIC_GROUP"}
MEDIA_TYPES = {"IMAGE", "FILE", "AUDIO", "MEDIA", "STICKER"}
_UNSUPPORTED_PLACEHOLDER_PATTERNS = (
    re.compile(
        r"^(?:the|your)?\s*current\s+version\s+(?:doesn['’]t|does\s+not)\s+support\s+viewing\s+this\s+message[\s.!。！]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^please\s+(?:upgrade|update)\b.*\bview\s+this\s+message[\s.!。！]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:当前版本|该版本|此版本)?(?:暂)?不支持查看(?:此|该|这条)?消息(?:[，,。.\s]*请升级.*)?[\s.!。！]*$",
    ),
)


def is_unsupported_placeholder(text: str) -> bool:
    """Return True when a message body is solely Feishu's client-version downgrade placeholder."""
    raw = str(text or "").strip()
    if not raw:
        return False
    cleaned = re.sub(r"^\s*\[富文本\]\s*", "", raw).strip().strip('"\'“”‘’').strip()
    if not cleaned or len(cleaned) > 160:
        return False
    return any(p.match(cleaned) for p in _UNSUPPORTED_PLACEHOLDER_PATTERNS)


def load_env_file(env_path: Path) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not env_path.is_file():
        return result
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            result[k] = v
    return result


class EnvConfig:
    def __init__(self, larkx_dir: Optional[str] = None):
        self.larkx_dir = avatar_paths.get_larkx_dir(larkx_dir)
        self.env = load_env_file(self.larkx_dir / ".env")
        home_raw = os.environ.get("LARKX_HOME") or self.env.get("LARKX_HOME")
        self.data_dir = (
            Path(home_raw).expanduser().resolve()
            if home_raw
            else (self.larkx_dir / "data").resolve()
        )
        self.db_path = self.data_dir / "messages.db"
        self.cred_path = self.data_dir / "credentials.json"
        self.log_path = self.data_dir / "listen.log"
        self.health_path = self.data_dir / "listener_health.json"
        self.pid_path = self.data_dir / "listener.pid"
        self.venv_python = platform_compat.find_venv_python(self.larkx_dir)

    def my_user_id(self) -> str:
        if not self.cred_path.is_file():
            return ""
        try:
            data = json.loads(self.cred_path.read_text(encoding="utf-8"))
            return str(data.get("user_id") or "")
        except Exception:
            return ""


def format_ts(ts: Any) -> str:
    if ts is None or ts == "" or ts == 0:
        return ""
    try:
        val = float(ts)
        if val > 1e11:  # defensive ms -> s
            val /= 1000.0
        return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def open_ro_db(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"messages.db not found at {db_path}")
    con = sqlite3.connect(platform_compat.sqlite_ro_uri(db_path), uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    return con


_PYTHON_EXE_RE = re.compile(r"^pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
_PYTHON_VALUE_FLAGS = {"-W", "-X", "--check-hash-based-pycs"}


def _exe_basename_lower(path_or_name: str) -> str:
    raw = str(path_or_name or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    return re.split(r"[\\/]", raw)[-1].lower()


def _parse_windows_argv(cmd: str) -> List[str]:
    """Tokenize a Windows CommandLine string following Win32 quoting rules."""
    tokens: List[str] = []
    buf: List[str] = []
    in_quotes = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch.isspace() and not in_quotes:
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        if ch == "\\":
            bs_count = 0
            while i < n and cmd[i] == "\\":
                bs_count += 1
                i += 1
            if i < n and cmd[i] == '"':
                buf.append("\\" * (bs_count // 2))
                if bs_count % 2 == 1:
                    buf.append('"')
                else:
                    in_quotes = not in_quotes
                i += 1
            else:
                buf.append("\\" * bs_count)
            continue
        if ch == '"':
            in_quotes = not in_quotes
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    # Strip any remaining single-quote wrappers (e.g. PowerShell-quoted tokens)
    cleaned: List[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == "'" and tok[-1] == "'":
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    return cleaned


def _parse_cmdline_argv(cmd: str, *, is_windows: bool) -> List[str]:
    raw = str(cmd or "").strip()
    if not raw:
        return []
    if is_windows:
        return _parse_windows_argv(raw)
    try:
        return shlex.split(raw, posix=True)
    except ValueError:
        return [t.strip('"').strip("'") for t in raw.split()]


def _first_positional(args: List[str]) -> str:
    for tok in args:
        if not tok:
            continue
        if tok == "--":
            return ""
        if tok.startswith("-"):
            continue
        return tok
    return ""


def _has_agent_flag(args: List[str]) -> bool:
    for tok in args:
        clean = tok.strip('"').strip("'")
        if clean == "--agent" or clean.startswith("--agent="):
            return True
    return False


def _classify_listener_proc(
    cmd: str,
    *,
    exe_name: str = "",
    exe_path: str = "",
    is_windows: bool = False,
) -> Optional[Dict[str, Any]]:
    """Verify a process is a genuine `larkx.cli listen` or `lark listen` entrypoint.

    Strictly checks the executable name/path and parsed argv so wrapper shells
    (PowerShell/cmd/sh), `python -c`, and `larkx_watch.py` are never misidentified.
    Returns `{"has_agent": bool}` on match, or `None` otherwise.
    """
    argv = _parse_cmdline_argv(cmd, is_windows=is_windows)
    if not argv:
        return None

    proc_exe = _exe_basename_lower(exe_path) or _exe_basename_lower(exe_name)
    argv0_exe = _exe_basename_lower(argv[0])
    actual_exe = proc_exe or argv0_exe

    # Case 1: Direct `lark` / `lark.exe` console entrypoint
    if actual_exe in ("lark", "lark.exe"):
        sub_args = argv[1:]
        if _first_positional(sub_args) == "listen":
            return {"has_agent": _has_agent_flag(sub_args)}
        return None

    # Case 2: Python interpreter running `-m larkx.cli listen` or console script `.../lark listen`
    if _PYTHON_EXE_RE.match(actual_exe):
        i = 1
        while i < len(argv):
            tok = argv[i]
            if tok == "-c":
                return None
            if tok == "-m":
                if i + 1 < len(argv) and argv[i + 1] == "larkx.cli":
                    mod_args = argv[i + 2 :]
                    if _first_positional(mod_args) == "listen":
                        return {"has_agent": _has_agent_flag(mod_args)}
                return None
            if tok in _PYTHON_VALUE_FLAGS:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            # First positional arg to python is a script path: only accept `lark` console wrapper
            script_base = _exe_basename_lower(tok)
            if script_base in ("lark", "lark.exe", "lark-script.py"):
                sub_args = argv[i + 1 :]
                if _first_positional(sub_args) == "listen":
                    return {"has_agent": _has_agent_flag(sub_args)}
            return None
        return None

    return None


def _read_listener_pid_info(pid_path: Optional[Path]) -> Optional[Dict[str, Any]]:
    """Read diagnostic metadata from `listener.pid` (never used as termination authority)."""
    if pid_path is None or not pid_path.is_file():
        return None
    try:
        raw = pid_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return None
        if raw.startswith("{"):
            data = json.loads(raw)
            if isinstance(data, dict):
                pid_val = int(data.get("pid") or 0)
                if pid_val > 0:
                    return {**data, "pid": pid_val, "alive": platform_compat.is_pid_alive(pid_val)}
                return None
        pid_val = int(raw.splitlines()[0].strip())
        if pid_val > 0:
            return {"pid": pid_val, "alive": platform_compat.is_pid_alive(pid_val)}
    except Exception:
        return None
    return None


def _find_listener_procs_windows(pid_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    me = os.getpid()
    found: List[Dict[str, Any]] = []
    ps_cmd = (
        "Get-CimInstance Win32_Process "
        "| Where-Object { $_.CommandLine -and ($_.CommandLine -match 'larkx\\.cli' -or $_.CommandLine -match 'lark') } "
        "| Select-Object ProcessId, Name, ExecutablePath, CommandLine "
        "| ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=15,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:200]
            print(f"WARN find_listener_procs: CIM query failed ({err_msg})", file=sys.stderr)
            return []
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0 or pid == me:
                continue
            cmd = str(item.get("CommandLine") or "").strip()
            exe_name = str(item.get("Name") or "").strip()
            exe_path = str(item.get("ExecutablePath") or "").strip()
            matched = _classify_listener_proc(
                cmd,
                exe_name=exe_name,
                exe_path=exe_path,
                is_windows=True,
            )
            if matched is not None:
                found.append({"pid": pid, "cmd": cmd, "has_agent": bool(matched["has_agent"])})
    except Exception as e:
        print(f"WARN find_listener_procs: CIM query error ({e})", file=sys.stderr)
        return []
    return found


def find_listener_procs(pid_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return verified active `larkx.cli listen` / `lark listen` processes without matching ourselves."""
    if platform_compat.IS_WINDOWS:
        return _find_listener_procs_windows(pid_path=pid_path)

    out = subprocess.check_output(
        ["ps", "-eo", "pid=,args="],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    me = os.getpid()
    found: List[Dict[str, Any]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == me:
            continue
        cmd = parts[1]
        matched = _classify_listener_proc(cmd, is_windows=False)
        if matched is not None:
            found.append({"pid": pid, "cmd": cmd, "has_agent": bool(matched["has_agent"])})
    return found


def run_larkx_py(
    cfg: EnvConfig, code: str, payload: Optional[Dict[str, Any]] = None, timeout: int = 60
) -> Tuple[int, str, str]:
    env = platform_compat.utf8_env()
    env["PYTHONPATH"] = str(cfg.larkx_dir) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    proc = subprocess.run(
        [str(cfg.venv_python), "-c", code],
        cwd=str(cfg.larkx_dir),
        env=env,
        input=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        **platform_compat.subprocess_hidden_kwargs(),
    )
    return proc.returncode, proc.stdout, proc.stderr


def has_media(msg_type_name: str, content: str) -> bool:
    if (msg_type_name or "").upper() in MEDIA_TYPES:
        return True
    if (msg_type_name or "").upper() == "POST" and any(
        tag in (content or "") for tag in ("[图片]", "[视频]", "[文件]")
    ):
        return True
    return False


def format_event_line(row: sqlite3.Row, max_chars: int = 400) -> str:
    ts = format_ts(row["create_time"]) or str(row["stored_at"] or "")[:19]
    chat_label = f"{row['chat_id']}({row['chat_name']})" if row["chat_name"] else str(row["chat_id"])
    sender = row["sender_name"] or row["sender_id"] or "?"
    mtype = row["msg_type_name"] or str(row["msg_type"] or "")
    ctype_val = row["chat_type"] if "chat_type" in row.keys() else 0
    ctype_name = CHAT_TYPE_NAMES.get(int(ctype_val or 0), "")
    content = (row["content"] or "").replace("\r\n", "\n").replace("\n", " / ").strip()
    if max_chars > 0 and len(content) > max_chars:
        content = content[:max_chars] + "…[truncated]"
    extras: List[str] = []
    if ctype_name and ctype_name != "UNKNOWN":
        extras.append(f"ctype={ctype_name}")
    if row["anchor"]:
        extras.append(f"anchor={row['anchor']}")
    if has_media(mtype, row["content"] or ""):
        extras.append("[HAS_MEDIA]")
    extra_str = (" " + " ".join(extras)) if extras else ""
    return (
        f"[id={row['id']} msg_id={row['msg_id']} {ts}] "
        f"chat={chat_label} sender={sender} dir={row['direction']} type={mtype}{extra_str} | {content}"
    )


# ---------------------------------------------------------------------------
# Subcommand: status
# ---------------------------------------------------------------------------
def cmd_status(cfg: EnvConfig, args: argparse.Namespace) -> int:
    procs = find_listener_procs(pid_path=cfg.pid_path)
    db_info: Dict[str, Any] = {"exists": cfg.db_path.is_file(), "path": str(cfg.db_path)}
    if cfg.db_path.is_file():
        con = open_ro_db(cfg.db_path)
        try:
            row = con.execute(
                "SELECT MAX(id) AS max_id, COUNT(*) AS total, MAX(stored_at) AS latest_stored FROM messages"
            ).fetchone()
            db_info.update(
                {
                    "max_id": row["max_id"] or 0,
                    "total_messages": row["total"] or 0,
                    "latest_stored_at": row["latest_stored"],
                }
            )
        finally:
            con.close()

    auth_info: Dict[str, Any] = {
        "cred_exists": cfg.cred_path.is_file(),
        "user_id": cfg.my_user_id(),
    }
    if args.check_auth:
        code = (
            "import json\n"
            "from larkx.auth import LarkAuth\n"
            "a = LarkAuth()\n"
            "ok, msg = a.validate(fetch_profile=True)\n"
            "if ok:\n"
            "    a.save()\n"
            "print(json.dumps({'ok': ok, 'message': msg, 'region': a.region.name, 'user_id': a.user_id}, ensure_ascii=False))\n"
        )
        rc, out, err = run_larkx_py(cfg, code, timeout=30)
        if rc == 0 and out.strip():
            auth_info["live_check"] = json.loads(out.strip().splitlines()[-1])
        else:
            auth_info["live_check"] = {"ok": False, "error": (err or out).strip()}

    health_info: Optional[Dict[str, Any]] = None
    if cfg.health_path.is_file():
        try:
            health_info = json.loads(cfg.health_path.read_text(encoding="utf-8"))
        except Exception:
            health_info = None

    pid_file_info = _read_listener_pid_info(cfg.pid_path)
    elevated_hint = ""
    if (
        platform_compat.IS_WINDOWS
        and not procs
        and isinstance(pid_file_info, dict)
        and pid_file_info.get("alive")
    ):
        elevated_hint = (
            "listener.pid points to a live PID that standard-user CIM could not inspect. "
            "如曾用管理员终端启动过旧进程，普通权限终端的 CIM 可能读不到其命令行，请在原管理员终端停止旧进程后改用普通权限运行。"
        )

    result = {
        "larkx_dir": str(cfg.larkx_dir),
        "data_dir": str(cfg.data_dir),
        "log_path": str(cfg.log_path),
        "health_path": str(cfg.health_path),
        "env_flags": {
            "LARKX_REGION": cfg.env.get("LARKX_REGION"),
            "LARKX_AGENT_BACKEND": cfg.env.get("LARKX_AGENT_BACKEND"),
            "LARKX_MARK_READ": cfg.env.get("LARKX_MARK_READ"),
        },
        "listener_running": len(procs) > 0,
        "listener_procs": procs,
        "listener_pid_file": pid_file_info,
        "listener_health": health_info,
        "db": db_info,
        "auth": auth_info,
        "lark_cli_path": platform_compat.find_lark_cli(),
    }
    if elevated_hint:
        result["elevated_process_hint"] = elevated_hint
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: ensure-listener / stop-listener
# ---------------------------------------------------------------------------
def cmd_ensure_listener(cfg: EnvConfig, args: argparse.Namespace) -> int:
    procs = find_listener_procs(pid_path=cfg.pid_path)
    for p in procs:
        if p["has_agent"]:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "status": "AGENT_MODE_RUNNING",
                        "error": "Existing listener is running with --agent (auto-reply). Stop it before starting receive-only listen.",
                        "proc": p,
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 1
    if procs:
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "ALREADY_RUNNING",
                    "pids": [p["pid"] for p in procs],
                    "log_path": str(cfg.log_path),
                },
                ensure_ascii=False,
            )
        )
        return 0

    # Verify auth before spawning background daemon
    code = (
        "import json\n"
        "from larkx.auth import LarkAuth\n"
        "a = LarkAuth()\n"
        "ok, msg = a.validate(fetch_profile=True)\n"
        "if ok:\n"
        "    a.save()\n"
        "print(json.dumps({'ok': ok, 'message': msg}, ensure_ascii=False))\n"
    )
    rc, out, err = run_larkx_py(cfg, code, timeout=30)
    if rc != 0 or not out.strip():
        print(
            json.dumps(
                {"ok": False, "status": "AUTH_CHECK_ERROR", "error": (err or out).strip()},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    auth_res = json.loads(out.strip().splitlines()[-1])
    if not auth_res.get("ok"):
        print(
            json.dumps(
                {
                    "ok": False,
                    "status": "AUTH_EXPIRED",
                    "message": auth_res.get("message"),
                    "action": f"cd {cfg.larkx_dir} && {cfg.venv_python} -m larkx.cli auth qr",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1

    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    start_offset = cfg.log_path.stat().st_size if cfg.log_path.is_file() else 0

    env = platform_compat.utf8_env()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(cfg.larkx_dir) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )

    listener_python = (
        platform_compat.find_pythonw(cfg.venv_python)
        if platform_compat.IS_WINDOWS
        else cfg.venv_python
    )

    with open(cfg.log_path, "ab") as log_f:
        proc = subprocess.Popen(
            [str(listener_python), "-m", "larkx.cli", "listen"],
            cwd=str(cfg.larkx_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            close_fds=True,
            **platform_compat.subprocess_hidden_kwargs(detached=True),
        )
    try:
        pid_meta = {
            "pid": proc.pid,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "exe": str(listener_python),
            "cmd_marker": "larkx.cli listen",
        }
        platform_compat.atomic_write_text(cfg.pid_path, json.dumps(pid_meta, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass

    deadline = time.time() + max(3.0, float(args.wait_secs))
    connected = False
    tail_text = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        if cfg.log_path.is_file():
            with open(cfg.log_path, "rb") as rf:
                rf.seek(start_offset)
                tail_text = rf.read().decode("utf-8", errors="replace")
            if "WS 已连接" in tail_text:
                connected = True
                break
            if "AuthExpired" in tail_text or "EXPIRED" in tail_text:
                break
        time.sleep(0.4)

    if connected and proc.poll() is None:
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "STARTED",
                    "pid": proc.pid,
                    "log_path": str(cfg.log_path),
                    "receive_only": True,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if proc.poll() is not None:
        try:
            cfg.pid_path.unlink(missing_ok=True)
        except OSError:
            pass

    print(
        json.dumps(
            {
                "ok": False,
                "status": "START_FAILED",
                "pid": proc.pid,
                "returncode": proc.poll(),
                "log_tail": tail_text[-1000:],
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )
    return 1


def cmd_stop_listener(cfg: EnvConfig, args: argparse.Namespace) -> int:
    procs = find_listener_procs(pid_path=cfg.pid_path)
    if not procs:
        pid_info = _read_listener_pid_info(cfg.pid_path)
        payload: Dict[str, Any] = {"ok": True, "status": "NOT_RUNNING"}
        if platform_compat.IS_WINDOWS and isinstance(pid_info, dict) and pid_info.get("alive"):
            payload["hint"] = (
                "No CIM-verified listener found, though listener.pid references a live PID (NOT killed for safety). "
                "如曾用管理员终端启动过旧进程，普通权限终端的 CIM 可能读不到其命令行，请以普通权限重装或在原管理员终端停止旧进程。"
            )
        try:
            cfg.pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    stopped: List[int] = []
    for p in procs:
        pid = int(p["pid"])
        platform_compat.terminate_pid(pid, force=False, timeout=3.0)
        stopped.append(pid)
    still = [int(p["pid"]) for p in find_listener_procs(pid_path=cfg.pid_path)]
    killed: List[int] = []
    if still and getattr(args, "force", False):
        for pid in still:
            platform_compat.terminate_pid(pid, force=True, timeout=2.0)
            killed.append(pid)
        time.sleep(0.3)
        still = [int(p["pid"]) for p in find_listener_procs(pid_path=cfg.pid_path)]
    if not still:
        try:
            cfg.pid_path.unlink(missing_ok=True)
        except OSError:
            pass
    print(
        json.dumps(
            {
                "ok": len(still) == 0,
                "stopped_pids": stopped,
                "killed_pids": killed,
                "remaining_pids": still,
            },
            ensure_ascii=False,
        )
    )
    return 0 if not still else 1


# ---------------------------------------------------------------------------
# Subcommand: resolve
# ---------------------------------------------------------------------------
def cmd_resolve(cfg: EnvConfig, args: argparse.Namespace) -> int:
    if args.open_p2p:
        code = (
            "import json, sys\n"
            "from larkx.auth import LarkAuth\n"
            "from larkx.client import LarkClient\n"
            "uid = json.loads(sys.stdin.read())['user_id']\n"
            "c = LarkClient(LarkAuth())\n"
            "cid = c.create_chat(uid)\n"
            "print(json.dumps({'ok': bool(cid), 'user_id': uid, 'chat_id': str(cid or '')}, ensure_ascii=False))\n"
        )
        rc, out, err = run_larkx_py(cfg, code, payload={"user_id": args.open_p2p}, timeout=30)
        if rc != 0:
            print((err or out).strip(), file=sys.stderr)
            return 1
        print(out.strip().splitlines()[-1])
        return 0

    query = args.query or ""
    result: Dict[str, Any] = {"query": query, "local_matches": []}

    if cfg.db_path.is_file():
        con = open_ro_db(cfg.db_path)
        try:
            like = f"%{query}%"
            rows = con.execute(
                """
                SELECT
                    m.chat_id,
                    COALESCE(NULLIF(c.name, ''), MAX(NULLIF(m.chat_name, '')), '') AS chat_name,
                    COALESCE(c.chat_type, MAX(m.chat_type), 0) AS chat_type,
                    MAX(m.id) AS max_id,
                    MAX(m.create_time) AS last_ts,
                    COUNT(*) AS msg_count
                FROM messages m
                LEFT JOIN chats c ON c.chat_id = m.chat_id
                WHERE m.chat_name LIKE ? OR m.sender_name LIKE ? OR c.name LIKE ? OR m.chat_id = ?
                GROUP BY m.chat_id
                ORDER BY max_id DESC
                LIMIT ?
                """,
                (like, like, like, query, args.limit),
            ).fetchall()
            seen_ids = set()
            for r in rows:
                seen_ids.add(r["chat_id"])
                sample = con.execute(
                    "SELECT sender_name, direction, substr(replace(content,char(10),' '),1,80) AS snippet "
                    "FROM messages WHERE id = ?",
                    (r["max_id"],),
                ).fetchone()
                result["local_matches"].append(
                    {
                        "chat_id": r["chat_id"],
                        "chat_name": r["chat_name"],
                        "chat_type": CHAT_TYPE_NAMES.get(r["chat_type"], str(r["chat_type"])),
                        "max_id": r["max_id"],
                        "last_time": format_ts(r["last_ts"]),
                        "msg_count": r["msg_count"],
                        "latest_snippet": (
                            f"{sample['sender_name'] or '?'}({sample['direction']}): {sample['snippet']}"
                            if sample
                            else ""
                        ),
                    }
                )
            # Also check chats table entries that might have 0 messages locally
            chat_rows = con.execute(
                "SELECT chat_id, name, chat_type, updated_at FROM chats WHERE name LIKE ? OR chat_id = ? ORDER BY updated_at DESC LIMIT ?",
                (like, query, args.limit),
            ).fetchall()
            for cr in chat_rows:
                if cr["chat_id"] not in seen_ids:
                    result["local_matches"].append(
                        {
                            "chat_id": cr["chat_id"],
                            "chat_name": cr["name"] or "",
                            "chat_type": CHAT_TYPE_NAMES.get(cr["chat_type"], str(cr["chat_type"])),
                            "max_id": 0,
                            "last_time": str(cr["updated_at"] or ""),
                            "msg_count": 0,
                            "latest_snippet": "",
                        }
                    )
        finally:
            con.close()

    if args.remote or (query and not result["local_matches"]):
        code = (
            "import json, re, sys\n"
            "from larkx.auth import LarkAuth\n"
            "from larkx.client import LarkClient\n"
            "q = json.loads(sys.stdin.read())['query']\n"
            "c = LarkClient(LarkAuth())\n"
            "res = c.search(q)\n"
            "cleaned = []\n"
            "for item in res:\n"
            "    title = re.sub(r'</?h>', '', item.get('title', ''))\n"
            "    cleaned.append({'type': item.get('type'), 'id': str(item.get('id')), 'title': title})\n"
            "print(json.dumps(cleaned, ensure_ascii=False))\n"
        )
        rc, out, err = run_larkx_py(cfg, code, payload={"query": query}, timeout=30)
        if rc == 0 and out.strip():
            result["remote_matches"] = json.loads(out.strip().splitlines()[-1])
            result["remote_note"] = (
                "For type=='group', `id` IS the numeric chat_id. "
                "For type=='user', `id` is user_id — run `resolve --open-p2p <id>` to obtain the numeric P2P chat_id."
            )
        else:
            result["remote_error"] = (err or out).strip()

    if args.with_oc:
        lark_cli = platform_compat.find_lark_cli()
        if not lark_cli:
            result["oc_error"] = "lark-cli not found on PATH"
        else:
            proc = subprocess.run(
                [
                    lark_cli,
                    "im",
                    "+chat-list",
                    "--as",
                    "user",
                    "--types",
                    "p2p,group",
                    "--sort",
                    "active_time",
                    "--page-size",
                    "100",
                    "--json",
                ],
                text=True,
                encoding="utf-8",
                errors="replace",
                env=platform_compat.utf8_env(),
                capture_output=True,
                timeout=30,
                **platform_compat.subprocess_hidden_kwargs(),
            )
            if proc.returncode == 0:
                try:
                    data = json.loads(proc.stdout)
                    items = (
                        (data.get("data") or {}).get("chats")
                        or (data.get("data") or {}).get("items")
                        or data.get("chats")
                        or data.get("items")
                        or (data if isinstance(data, list) else [])
                    )
                    ql = query.lower()
                    matched = []
                    for it in items:
                        name = str(it.get("name") or it.get("chat_name") or "")
                        cid = str(it.get("chat_id") or "")
                        if not ql or ql in name.lower() or ql in cid.lower():
                            matched.append(
                                {
                                    "oc_chat_id": cid,
                                    "name": name,
                                    "chat_mode": it.get("chat_mode") or it.get("chat_type"),
                                }
                            )
                    result["oc_matches"] = matched[: args.limit]
                except Exception as e:
                    result["oc_error"] = f"parse error: {e}"
            else:
                result["oc_error"] = (proc.stderr or proc.stdout).strip()[:400]

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Subcommand: cursor
# ---------------------------------------------------------------------------
def cmd_cursor(cfg: EnvConfig, args: argparse.Namespace) -> int:
    con = open_ro_db(cfg.db_path)
    try:
        global_max = con.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
        res: Dict[str, Any] = {"global_max_id": global_max}
        if args.chat_id:
            row = con.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id, COUNT(*) AS cnt FROM messages WHERE chat_id = ?",
                (str(args.chat_id),),
            ).fetchone()
            res["chat_id"] = str(args.chat_id)
            res["chat_max_id"] = row["max_id"]
            res["chat_message_count"] = row["cnt"]
            # Use global_max when chat has no local rows yet so watch won't scan unrelated history
            res["recommended_since_id"] = row["max_id"] if row["max_id"] > 0 else global_max
        print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        con.close()
    return 0


# ---------------------------------------------------------------------------
# Subcommand: watch
# ---------------------------------------------------------------------------
def _load_state(path: Path) -> Optional[int]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return int(data["last_id"])
    except Exception:
        return None


def _save_state(path: Path, last_id: int, chat_ids: List[str]) -> None:
    platform_compat.atomic_write_text(
        path,
        json.dumps(
            {
                "last_id": last_id,
                "chat_ids": chat_ids,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )


def _detect_my_names(db_path: Path, my_uid: str) -> List[str]:
    if not my_uid or not db_path.is_file():
        return []
    con = open_ro_db(db_path)
    try:
        rows = con.execute(
            "SELECT DISTINCT sender_name FROM messages "
            "WHERE sender_id = ? AND sender_name IS NOT NULL AND sender_name != '' AND sender_name != '我' "
            "LIMIT 5",
            (my_uid,),
        ).fetchall()
        return [str(r["sender_name"]).strip() for r in rows if str(r["sender_name"]).strip()]
    finally:
        con.close()


def _is_mentioned(content: str, mention_names: List[str], include_at_all: bool) -> bool:
    if not content:
        return False
    if include_at_all and ("@所有人" in content or "@All" in content):
        return True
    for name in mention_names:
        if name and f"@{name}" in content:
            return True
    return False


def _query_new_rows(
    db_path: Path,
    last_id: int,
    chat_ids: List[str],
    direction: str,
    my_uid: str,
    inbox: bool = False,
    mention_names: Optional[List[str]] = None,
    include_at_all: bool = False,
    ignore_chat_ids: Optional[List[str]] = None,
    ignore_sender_ids: Optional[List[str]] = None,
    ignore_sender_names: Optional[List[str]] = None,
    bot_mention_names: Optional[List[str]] = None,
    bot_mention_exclude_chat_ids: Optional[List[str]] = None,
    include_topic_followups: bool = False,
    topic_followup_checker: Optional[Callable[[sqlite3.Row], bool]] = None,
) -> Tuple[List[sqlite3.Row], int]:
    con = open_ro_db(db_path)
    try:
        clauses = ["id > ?"]
        params: List[Any] = [last_id]
        if chat_ids and not inbox:
            placeholders = ",".join("?" for _ in chat_ids)
            clauses.append(f"chat_id IN ({placeholders})")
            params.extend(chat_ids)
        if ignore_chat_ids:
            placeholders = ",".join("?" for _ in ignore_chat_ids)
            clauses.append(f"chat_id NOT IN ({placeholders})")
            params.extend(ignore_chat_ids)
        if direction == "in":
            clauses.append("direction = 'in'")
            if my_uid:
                clauses.append("(sender_id IS NULL OR sender_id != ?)")
                params.append(my_uid)
        sql = (
            "SELECT id, msg_id, chat_id, chat_name, chat_type, scope, position, "
            "root_id, parent_id, sender_id, sender_name, direction, "
            "msg_type, msg_type_name, anchor, create_time, stored_at, content "
            f"FROM messages WHERE {' AND '.join(clauses)} ORDER BY id ASC"
        )
        raw_rows = con.execute(sql, params).fetchall()
        max_seen_id = last_id
        if raw_rows:
            max_seen_id = max(max_seen_id, int(raw_rows[-1]["id"]))

        ign_sids = {str(x).strip() for x in (ignore_sender_ids or []) if str(x).strip()}
        ign_snames = {str(x).strip() for x in (ignore_sender_names or []) if str(x).strip()}
        if ign_sids or ign_snames:
            raw_rows = [
                r
                for r in raw_rows
                if str(r["sender_id"] or "").strip() not in ign_sids
                and str(r["sender_name"] or "").strip() not in ign_snames
            ]

        if not inbox:
            return raw_rows, max_seen_id

        allow_chats = set(chat_ids)
        m_names = mention_names or []
        b_names = [str(x).strip() for x in (bot_mention_names or []) if str(x).strip()]
        b_excl_chats = {str(x).strip() for x in (bot_mention_exclude_chat_ids or []) if str(x).strip()}
        matched: List[sqlite3.Row] = []
        for r in raw_rows:
            cid = str(r["chat_id"])
            ctype = int(r["chat_type"] or 0)
            content = r["content"] or ""
            if cid in allow_chats:
                matched.append(r)
            elif ctype == 1:  # P2P private chat
                matched.append(r)
            elif ctype in (2, 3):
                if _is_mentioned(content, m_names, include_at_all):
                    matched.append(r)
                elif b_names and cid not in b_excl_chats and _is_mentioned(content, b_names, False):
                    matched.append(r)
                elif include_topic_followups and cid not in b_excl_chats and topic_followup_checker is not None:
                    mid = str(r["msg_id"] or "").strip()
                    root_id = str(r["root_id"] or "").strip()
                    parent_id = str(r["parent_id"] or "").strip()
                    anchor = str(r["anchor"] or "").strip()
                    scope = str(r["scope"] or "").strip().lower()
                    pos = int(r["position"] or 0)
                    has_topic_ref = bool(
                        (root_id and root_id != mid)
                        or (anchor and anchor != mid)
                        or parent_id
                        or scope == "topic"
                        or pos == -3
                    )
                    if has_topic_ref:
                        try:
                            if topic_followup_checker(r):
                                matched.append(r)
                        except Exception:
                            pass
        return matched, max_seen_id
    finally:
        con.close()


def _parse_csv_arg(values: Optional[List[str]]) -> List[str]:
    result: List[str] = []
    if not values:
        return result
    for item in values:
        for part in item.split(","):
            p = part.strip()
            if p and p not in result:
                result.append(p)
    return result


def cmd_watch(cfg: EnvConfig, args: argparse.Namespace) -> int:
    chat_ids = _parse_csv_arg(args.chat_id)
    ignore_chat_ids = _parse_csv_arg(args.ignore_chat_id)
    mention_names = _parse_csv_arg(args.mention_name)

    if not chat_ids and not args.all and not args.inbox:
        print("Error: pass at least one --chat-id <numeric_id>, --inbox, or --all.", file=sys.stderr)
        return 1

    state_path = Path(args.state_file).expanduser().resolve() if args.state_file else None
    my_uid = cfg.my_user_id()

    if args.inbox and not mention_names:
        mention_names = _detect_my_names(cfg.db_path, my_uid)

    last_id: Optional[int] = args.since_id
    if last_id is None and state_path is not None:
        last_id = _load_state(state_path)
    if last_id is None:
        con = open_ro_db(cfg.db_path)
        try:
            last_id = int(con.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0])
        finally:
            con.close()
        if state_path is not None:
            _save_state(state_path, last_id, chat_ids)

    deadline = (time.time() + float(args.wait)) if args.wait is not None else None

    while True:
        if not args.no_listener_check:
            procs = find_listener_procs(pid_path=cfg.pid_path)
            if not procs:
                print("LISTENER_DOWN: larkx.cli listen is not running", flush=True)
                return 2

        try:
            rows, max_seen_id = _query_new_rows(
                cfg.db_path,
                last_id,
                chat_ids,
                args.direction,
                my_uid,
                inbox=args.inbox,
                mention_names=mention_names,
                include_at_all=args.include_at_all,
                ignore_chat_ids=ignore_chat_ids,
            )
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                time.sleep(0.5)
                continue
            raise

        if max_seen_id > last_id:
            last_id = max_seen_id
            if state_path is not None:
                _save_state(state_path, last_id, chat_ids)

        if rows:
            gate_cfg_path = Path(args.gate_config).expanduser().resolve() if getattr(args, "gate_config", None) else None
            gate_env_path = Path(args.gate_env).expanduser().resolve() if getattr(args, "gate_env", None) else None
            emitted_any = False
            if gate_cfg_path is not None:
                script_dir = str(Path(__file__).resolve().parent)
                if script_dir not in sys.path:
                    sys.path.insert(0, script_dir)
                import decision_gate

                for r in rows:
                    dec = decision_gate.evaluate_row(r, cfg.db_path, config_path=gate_cfg_path, env_path=gate_env_path)
                    if dec.get("action") == "IGNORE":
                        continue
                    line = format_event_line(r, max_chars=args.max_chars)
                    meta = f"[GATE layer={dec.get('layer','')} cat={dec.get('category','')} route={dec.get('route_hint','')} reason={dec.get('reason','')}]"
                    print(f"{line} {meta}", flush=True)
                    emitted_any = True
            else:
                for r in rows:
                    print(format_event_line(r, max_chars=args.max_chars), flush=True)
                    emitted_any = True
            if emitted_any and (args.once or args.wait is not None):
                return 0

        if args.once:
            return 0

        if deadline is not None and time.time() >= deadline:
            return 124

        time.sleep(max(0.5, float(args.interval)))


# ---------------------------------------------------------------------------
# Subcommand: recent
# ---------------------------------------------------------------------------
def cmd_recent(cfg: EnvConfig, args: argparse.Namespace) -> int:
    chat_id = str(args.chat_id)
    if args.sync:
        code = (
            "import json, sys\n"
            "from larkx.auth import LarkAuth\n"
            "from larkx.client import LarkClient\n"
            "from larkx.storage import Storage\n"
            "p = json.loads(sys.stdin.read())\n"
            "chat_id = str(p['chat_id'])\n"
            "count = int(p['count'])\n"
            "auth = LarkAuth()\n"
            "c = LarkClient(auth)\n"
            "st = Storage()\n"
            "info = c.get_chat_info(chat_id)\n"
            "if not info or not info.get('lastMessagePosition'):\n"
            "    print(json.dumps({'ok': False, 'error': 'cannot get lastMessagePosition'}))\n"
            "    sys.exit(1)\n"
            "last_pos = int(info['lastMessagePosition'])\n"
            "start = max(1, last_pos - count + 1)\n"
            "positions = list(range(start, last_pos + 1))\n"
            "chat_name = info.get('name') or st.get_chat_name(chat_id) or ''\n"
            "if chat_name:\n"
            "    ctype = info.get('type', 0) if isinstance(info.get('type'), int) else 0\n"
            "    st.update_chat_name(chat_id, chat_name, ctype)\n"
            "msgs = c.pull_history(chat_id, positions, save_storage=None)\n"
            "saved = 0\n"
            "name_cache = {}\n"
            "for m in msgs:\n"
            "    fid = str(m.get('from_id') or '')\n"
            "    is_own = bool(auth.user_id and fid == str(auth.user_id))\n"
            "    if fid and fid not in name_cache:\n"
            "        name_cache[fid] = c.get_user_name(fid, chat_id) or ''\n"
            "    sname = name_cache.get(fid, '')\n"
            "    if st.save_message(m, sender_name=sname, chat_name=chat_name, direction='out' if is_own else 'in'):\n"
            "        saved += 1\n"
            "print(json.dumps({'ok': True, 'pulled': len(msgs), 'newly_saved': saved}, ensure_ascii=False))\n"
        )
        rc, out, err = run_larkx_py(
            cfg, code, payload={"chat_id": chat_id, "count": max(args.limit, 10)}, timeout=60
        )
        if rc != 0:
            print(f"Sync warning: {(err or out).strip()}", file=sys.stderr)

    con = open_ro_db(cfg.db_path)
    try:
        if args.since_id is not None:
            rows = con.execute(
                "SELECT id, msg_id, chat_id, chat_name, sender_id, sender_name, direction, "
                "msg_type, msg_type_name, anchor, position, create_time, stored_at, content "
                "FROM messages WHERE chat_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (chat_id, args.since_id, args.limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id, msg_id, chat_id, chat_name, sender_id, sender_name, direction, "
                "msg_type, msg_type_name, anchor, position, create_time, stored_at, content "
                "FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (chat_id, args.limit),
            ).fetchall()
            rows = list(reversed(rows))
    finally:
        con.close()

    if args.json:
        items = []
        for r in rows:
            d = dict(r)
            d["local_time"] = format_ts(r["create_time"])
            d["has_media"] = has_media(r["msg_type_name"] or "", r["content"] or "")
            items.append(d)
        print(json.dumps(items, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            print(format_event_line(r, max_chars=0))
    return 0


# ---------------------------------------------------------------------------
# Subcommand / helper: refetch unsupported-version placeholder messages
# ---------------------------------------------------------------------------
REFETCH_LARKX_PY = r"""
import json, sys
from larkx.auth import LarkAuth
from larkx.client import LarkClient
from larkx.proto.decoders import is_unsupported_message_placeholder
from larkx.storage import Storage, _json_default

req = json.loads(sys.stdin.read())
msg_id = str(req.get("msg_id") or "").strip()
chat_id = str(req.get("chat_id") or "").strip()
position = int(req.get("position") or 0)
update_db = bool(req.get("update_db", True))

auth = LarkAuth()
client = LarkClient(auth)

picked = None
used_ver = ""
for ver in (client.DEFAULT_COMMAND_VERSION, "8.0.0"):
    try:
        if msg_id:
            msgs = client.pull_messages_by_ids([msg_id], save_storage=None, command_version=ver)
            if msgs and msgs[0].get("content") and not is_unsupported_message_placeholder(msgs[0]["content"]):
                picked = msgs[0]
                used_ver = ver
                break
    except Exception:
        pass
    try:
        if chat_id and position > 0:
            orig_ver = client.DEFAULT_COMMAND_VERSION
            client.DEFAULT_COMMAND_VERSION = ver
            try:
                msgs = client.pull_history(chat_id, [position], save_storage=None)
            finally:
                client.DEFAULT_COMMAND_VERSION = orig_ver
            for m in msgs:
                if (not msg_id or str(m.get("msg_id") or "") == msg_id) and m.get("content") and not is_unsupported_message_placeholder(m["content"]):
                    picked = m
                    used_ver = ver
                    break
            if picked is not None:
                break
    except Exception:
        pass

if not picked:
    print(json.dumps({"ok": False, "source": "larkx_gateway", "error": "still_placeholder_or_not_found"}, ensure_ascii=False))
    sys.exit(0)

if update_db:
    st = Storage()
    st.save_message(picked, sender_name=req.get("sender_name") or "", chat_name=req.get("chat_name") or "", direction=req.get("direction") or "in")

cdata_str = ""
if picked.get("content_data") is not None:
    cdata_str = json.dumps(picked.get("content_data"), ensure_ascii=False, default=_json_default)[:20000]

print(json.dumps({
    "ok": True,
    "source": f"larkx_gateway({used_ver})",
    "msg_id": str(picked.get("msg_id") or msg_id),
    "chat_id": str(picked.get("chat_id") or chat_id),
    "msg_type": int(picked.get("msg_type") or 0),
    "msg_type_name": str(picked.get("msg_type_name") or ""),
    "content": str(picked.get("content") or ""),
    "content_data": cdata_str,
}, ensure_ascii=False))
"""

_LARK_CLI_MSGTYPE_MAP = {
    "post": (2, "POST"),
    "file": (3, "FILE"),
    "text": (4, "TEXT"),
    "image": (5, "IMAGE"),
    "audio": (7, "AUDIO"),
    "sticker": (10, "STICKER"),
    "merge_forward": (11, "MERGE_FORWARD"),
    "interactive": (14, "CARD"),
    "media": (15, "MEDIA"),
}


def _update_db_message_content(
    db_path: Path,
    *,
    row_id: int = 0,
    msg_id: str = "",
    chat_id: str = "",
    msg_type: int = 0,
    msg_type_name: str = "",
    content: str = "",
    content_data: Optional[str] = None,
) -> bool:
    if not db_path.is_file() or not content:
        return False
    con = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        if row_id > 0:
            if content_data is not None:
                cur = con.execute(
                    "UPDATE messages SET msg_type = ?, msg_type_name = ?, content = ?, content_data = ? WHERE id = ?",
                    (int(msg_type), str(msg_type_name), str(content), str(content_data), int(row_id)),
                )
            else:
                cur = con.execute(
                    "UPDATE messages SET msg_type = ?, msg_type_name = ?, content = ? WHERE id = ?",
                    (int(msg_type), str(msg_type_name), str(content), int(row_id)),
                )
        elif msg_id and chat_id:
            if content_data is not None:
                cur = con.execute(
                    "UPDATE messages SET msg_type = ?, msg_type_name = ?, content = ?, content_data = ? WHERE msg_id = ? AND chat_id = ?",
                    (int(msg_type), str(msg_type_name), str(content), str(content_data), str(msg_id), str(chat_id)),
                )
            else:
                cur = con.execute(
                    "UPDATE messages SET msg_type = ?, msg_type_name = ?, content = ? WHERE msg_id = ? AND chat_id = ?",
                    (int(msg_type), str(msg_type_name), str(content), str(msg_id), str(chat_id)),
                )
        else:
            return False
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def _refetch_via_lark_cli(row: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
    """Secondary fallback: pull real message body via `lark-cli im +messages-search --as user`."""
    lark_cli = platform_compat.find_lark_cli()
    if not lark_cli:
        return {"ok": False, "source": "lark_cli", "error": "lark-cli not found"}
    ct = int(row.get("create_time") or 0)
    if ct > 10_000_000_000:
        ct //= 1000
    if ct <= 0:
        return {"ok": False, "source": "lark_cli", "error": "missing create_time"}

    start_iso = datetime.fromtimestamp(ct - 60).astimezone().isoformat(timespec="seconds")
    end_iso = datetime.fromtimestamp(ct + 60).astimezone().isoformat(timespec="seconds")
    cmd = [
        lark_cli,
        "im",
        "+messages-search",
        "--as",
        "user",
        "--start",
        start_iso,
        "--end",
        end_iso,
        "--page-size",
        "20",
        "--format",
        "json",
    ]
    ctype = int(row.get("chat_type") or 0)
    if ctype == 1:
        cmd.extend(["--chat-type", "p2p"])
    elif ctype in (2, 3):
        cmd.extend(["--chat-type", "group"])

    try:
        proc = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            capture_output=True,
            timeout=timeout,
            **platform_compat.subprocess_hidden_kwargs(),
        )
    except Exception as e:
        return {"ok": False, "source": "lark_cli", "error": str(e)}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {"ok": False, "source": "lark_cli", "error": (proc.stderr or proc.stdout or "rc!=0").strip()[:200]}

    try:
        payload = json.loads(proc.stdout)
    except Exception as e:
        return {"ok": False, "source": "lark_cli", "error": f"json_decode:{e}"}
    if not payload.get("ok"):
        return {"ok": False, "source": "lark_cli", "error": str(payload.get("error") or "not_ok")[:200]}

    messages = ((payload.get("data") or {}).get("messages")) or []
    want_pos = str(int(row.get("position") or 0)) if int(row.get("position") or 0) > 0 else ""
    want_sender = str(row.get("sender_name") or "").strip()

    candidates: List[Dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict) or m.get("deleted"):
            continue
        m_content = str(m.get("content") or "").strip()
        if not m_content or is_unsupported_placeholder(m_content):
            continue
        m_pos = str(m.get("message_position") or "").strip()
        m_sender = str(((m.get("sender") or {}).get("name")) or "").strip()
        if want_pos and m_pos == want_pos:
            if not want_sender or not m_sender or m_sender == want_sender:
                candidates = [m]
                break
        if not want_pos and want_sender and m_sender == want_sender:
            candidates.append(m)

    if len(candidates) != 1:
        return {
            "ok": False,
            "source": "lark_cli",
            "error": f"ambiguous_or_no_match(count={len(candidates)},pos={want_pos},sender={want_sender})",
        }

    hit = candidates[0]
    raw_mt = str(hit.get("msg_type") or "").strip().lower()
    mt_int, mt_name = _LARK_CLI_MSGTYPE_MAP.get(raw_mt, (int(row.get("msg_type") or 4), str(row.get("msg_type_name") or "TEXT")))
    body = str(hit.get("content") or "").strip()
    if mt_int == 2 and not body.startswith("[富文本]"):
        body = f"[富文本]\n{body}"
    return {
        "ok": True,
        "source": "lark_cli_search",
        "msg_id": str(row.get("msg_id") or ""),
        "chat_id": str(row.get("chat_id") or ""),
        "msg_type": mt_int,
        "msg_type_name": mt_name,
        "content": body,
        "open_message_id": str(hit.get("message_id") or ""),
    }


def refetch_unsupported_message(
    cfg: EnvConfig,
    row: Any,
    *,
    update_db: bool = True,
    timeout: int = 25,
) -> Dict[str, Any]:
    """Attempt to recover real content for an unsupported-version placeholder message.

    Order:
    1. LarkAgentX gateway (`PullMessagesByIdsRequest` / `PullMessagesByPositionsRequest` with modern version header)
    2. Official `lark-cli im +messages-search --as user` fallback
    """
    r = dict(row) if not isinstance(row, dict) else dict(row)
    msg_id = str(r.get("msg_id") or "").strip()
    chat_id = str(r.get("chat_id") or "").strip()
    row_id = int(r.get("id") or 0)
    errors: List[str] = []

    # Primary: LarkAgentX gateway
    try:
        rc, out, err = run_larkx_py(
            cfg,
            REFETCH_LARKX_PY,
            payload={
                "msg_id": msg_id,
                "chat_id": chat_id,
                "position": int(r.get("position") or 0),
                "sender_name": str(r.get("sender_name") or ""),
                "chat_name": str(r.get("chat_name") or ""),
                "direction": str(r.get("direction") or "in"),
                "update_db": update_db,
            },
            timeout=timeout,
        )
        if rc == 0 and out.strip():
            res = json.loads(out.strip().splitlines()[-1])
            if res.get("ok") and res.get("content") and not is_unsupported_placeholder(res["content"]):
                if update_db and row_id > 0:
                    _update_db_message_content(
                        cfg.db_path,
                        row_id=row_id,
                        msg_id=msg_id,
                        chat_id=chat_id,
                        msg_type=int(res.get("msg_type") or r.get("msg_type") or 0),
                        msg_type_name=str(res.get("msg_type_name") or r.get("msg_type_name") or ""),
                        content=str(res["content"]),
                        content_data=res.get("content_data") or None,
                    )
                return res
            errors.append(f"larkx_gateway:{res.get('error', 'empty')}")
        else:
            errors.append(f"larkx_gateway_rc{rc}:{(err or out).strip()[:160]}")
    except Exception as e:
        errors.append(f"larkx_gateway_exc:{e}")

    # Secondary: lark-cli user search
    cli_res = _refetch_via_lark_cli(r, timeout=min(timeout, 20))
    if cli_res.get("ok") and cli_res.get("content") and not is_unsupported_placeholder(cli_res["content"]):
        if update_db:
            _update_db_message_content(
                cfg.db_path,
                row_id=row_id,
                msg_id=msg_id,
                chat_id=chat_id,
                msg_type=int(cli_res.get("msg_type") or r.get("msg_type") or 0),
                msg_type_name=str(cli_res.get("msg_type_name") or r.get("msg_type_name") or ""),
                content=str(cli_res["content"]),
            )
        return cli_res
    errors.append(f"lark_cli:{cli_res.get('error', 'failed')}")
    return {"ok": False, "error": "; ".join(errors)}


def cmd_refetch(cfg: EnvConfig, args: argparse.Namespace) -> int:
    if not args.msg_id and args.db_id is None:
        print("Error: specify --msg-id <numeric_msg_id> or --db-id <sqlite_row_id>", file=sys.stderr)
        return 1
    row_dict: Dict[str, Any] = {"msg_id": str(args.msg_id or ""), "chat_id": str(args.chat_id or "")}
    if cfg.db_path.is_file():
        con = open_ro_db(cfg.db_path)
        try:
            if args.db_id is not None:
                row = con.execute("SELECT * FROM messages WHERE id = ?", (int(args.db_id),)).fetchone()
            else:
                row = con.execute(
                    "SELECT * FROM messages WHERE msg_id = ? ORDER BY id DESC LIMIT 1",
                    (str(args.msg_id),),
                ).fetchone()
            if row is not None:
                row_dict = dict(row)
        finally:
            con.close()
    res = refetch_unsupported_message(cfg, row_dict, update_db=not args.no_update_db)
    print(json.dumps({k: v for k, v in res.items() if k != "content_data"}, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


# ---------------------------------------------------------------------------
# Subcommand / helper: incremental active-feed backfill sync (WS miss recovery)
# ---------------------------------------------------------------------------
SYNC_ACTIVE_LARKX_PY = r"""
import json, sqlite3, sys, time
from pathlib import Path
import requests
from larkx.auth import AuthExpired, LarkAuth
from larkx.client import LarkClient
from larkx.storage import Storage

req = json.loads(sys.stdin.read())
db_path = Path(str(req["db_path"])).resolve()
db_ro_uri = f"{db_path.as_uri()}?mode=ro"
feed_count = max(1, int(req.get("feed_count") or 40))
max_chats = max(1, int(req.get("max_chats") or 6))
max_positions = max(1, int(req.get("max_positions_per_chat") or 20))
max_age_secs = max(0, int(req.get("max_age_secs") or 3600))
detect_interior_gaps = bool(req.get("detect_interior_gaps", True))
gap_window_positions = max(2, int(req.get("gap_window_positions") or 10))
gap_active_window_secs = max(60, int(req.get("gap_active_window_secs") or 1800))
ignore_set = {str(x).strip() for x in (req.get("ignore_chat_ids") or []) if str(x).strip()}
priority_set = {str(x).strip() for x in (req.get("priority_chat_ids") or []) if str(x).strip()}
empty_positions = dict(req.get("empty_positions") or {})
dry_run = bool(req.get("dry_run", False))

now = time.time()
api_calls = 0

try:
    auth = LarkAuth()
    client = LarkClient(auth)
    feed = client.pull_active_feed(count=feed_count)
    api_calls += 1
except AuthExpired as e:
    print(json.dumps({"ok": False, "auth_expired": True, "error": str(e)}, ensure_ascii=False))
    sys.exit(0)
except requests.HTTPError as e:
    status = getattr(e.response, "status_code", 0)
    print(json.dumps({"ok": False, "rate_limited": status == 429, "http_status": status, "error": str(e)}, ensure_ascii=False))
    sys.exit(0)
except Exception as e:
    print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
    sys.exit(0)

chats_map = dict(feed.get("chats") or {})
cards = list(feed.get("cards") or [])
card_upd_map = {}
ordered_cids = []
seen_cids = set()
for card in cards:
    cid = str(card.get("id") or "").strip()
    if cid and cid in chats_map and cid not in seen_cids:
        seen_cids.add(cid)
        ordered_cids.append(cid)
        card_upd_map[cid] = int(card.get("updateTime") or 0)
for cid in chats_map:
    cs = str(cid).strip()
    if cs and cs not in seen_cids:
        seen_cids.add(cs)
        ordered_cids.append(cs)

# Optionally batch-fetch configured priority chats not already in the top feed
missing_priority = [cid for cid in sorted(priority_set) if cid and cid not in chats_map and cid not in ignore_set]
if missing_priority:
    try:
        extra = client.get_chats_info(missing_priority)
        api_calls += 1
        for cid, ch in (extra or {}).items():
            cs = str(cid).strip()
            if cs and ch:
                chats_map[cs] = ch
                if cs not in seen_cids:
                    seen_cids.add(cs)
                    ordered_cids.append(cs)
    except Exception:
        pass

# Local SQLite read-only pass for positions, recent interior gaps, and name caches
con = sqlite3.connect(db_ro_uri, uri=True, timeout=5.0)
con.row_factory = sqlite3.Row
local_max_pos = {}
local_chat_names = {}
local_sender_names = {}
candidates = []
try:
    for cid in ordered_cids:
        if cid in ignore_set:
            continue
        ch = chats_map.get(cid)
        if not isinstance(ch, dict):
            continue
        rpos = int(ch.get("lastMessagePosition") or 0)
        if rpos <= 0:
            continue
        upd = int(ch.get("updateTime") or card_upd_map.get(cid) or 0)
        if upd > 10_000_000_000:
            upd //= 1000
        if max_age_secs > 0 and upd > 0 and (now - upd) > max_age_secs:
            continue

        c_row = con.execute("SELECT name, last_position FROM chats WHERE chat_id = ?", (cid,)).fetchone()
        m_row = con.execute(
            "SELECT COALESCE(MAX(position), 0) AS mp, MAX(NULLIF(chat_name, '')) AS cn FROM messages WHERE chat_id = ?",
            (cid,),
        ).fetchone()
        lpos = max(
            int(c_row["last_position"] or 0) if c_row else 0,
            int(m_row["mp"] or 0) if m_row else 0,
        )
        local_max_pos[cid] = lpos
        cname = str(ch.get("name") or (c_row["name"] if c_row and c_row["name"] else "") or (m_row["cn"] if m_row and m_row["cn"] else "") or "")
        if cname:
            local_chat_names[cid] = cname

        missing_set = set()
        reason_tags = []

        # Check A: tail lag (remote_pos > local_max_pos)
        if rpos > lpos:
            last_mid = str(ch.get("lastMessageId") or "").strip()
            skip_single_already_present = False
            if (rpos - lpos) == 1 and last_mid:
                ex = con.execute(
                    "SELECT position FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                    (cid, last_mid),
                ).fetchone()
                if ex is not None and int(ex["position"] or 0) > 0:
                    skip_single_already_present = True
            if not skip_single_already_present:
                if lpos > 0:
                    start_p = max(lpos + 1, rpos - max_positions + 1)
                else:
                    # Brand-new chat not in DB yet: pull only the latest 5 messages
                    start_p = max(1, rpos - 4)
                for p in range(start_p, rpos + 1):
                    if f"{cid}:{p}" not in empty_positions:
                        missing_set.add(p)
                if missing_set:
                    reason_tags.append(f"tail({lpos}->{rpos})")

        # Check B: recent interior position holes (catches burst WS drops like pos 5,7 while pos 6,8,9 arrived)
        if detect_interior_gaps and lpos > 0 and (upd == 0 or (now - upd) <= gap_active_window_secs):
            win_floor = max(1, rpos - gap_window_positions + 1)
            cutoff_ts = int(now - gap_active_window_secs)
            min_recent = con.execute(
                "SELECT MIN(position) AS min_p FROM messages "
                "WHERE chat_id = ? AND position >= ? AND position <= ? "
                "AND (CASE WHEN create_time > 10000000000 THEN create_time / 1000 ELSE create_time END) >= ?",
                (cid, win_floor, rpos, cutoff_ts),
            ).fetchone()
            if min_recent and min_recent["min_p"] is not None:
                scan_lo = int(min_recent["min_p"])
                scan_hi = min(lpos, rpos)
                if scan_hi > scan_lo:
                    present_rows = con.execute(
                        "SELECT position FROM messages WHERE chat_id = ? AND position BETWEEN ? AND ?",
                        (cid, scan_lo, scan_hi),
                    ).fetchall()
                    present = {int(pr["position"]) for pr in present_rows}
                    holes = []
                    for p in range(scan_lo, scan_hi + 1):
                        if p not in present and f"{cid}:{p}" not in empty_positions:
                            missing_set.add(p)
                            holes.append(p)
                    if holes:
                        reason_tags.append(f"holes({holes})")

        if not missing_set:
            continue

        missing_sorted = sorted(missing_set)[-max_positions:]
        ctype = ch.get("type") if isinstance(ch.get("type"), int) else 0
        # Prioritize: explicit priority chats > P2P chats > groups, then newest updateTime
        prio_rank = 2 if cid in priority_set else (1 if ctype == 1 else 0)
        candidates.append({
            "chat_id": cid,
            "chat_name": cname,
            "chat_type": ctype,
            "local_pos": lpos,
            "remote_pos": rpos,
            "update_time": upd,
            "positions": missing_sorted,
            "reasons": reason_tags,
            "prio_rank": prio_rank,
        })

    # Pre-load local sender name cache for selected chats to avoid unnecessary get_user_name calls
    candidates.sort(key=lambda item: (item["prio_rank"], item["update_time"]), reverse=True)
    selected = candidates[:max_chats]
    for item in selected:
        cid = item["chat_id"]
        for sr in con.execute(
            "SELECT DISTINCT sender_id, sender_name FROM messages WHERE chat_id = ? AND sender_id != '' AND sender_name != '' AND sender_name != '我'",
            (cid,),
        ).fetchall():
            local_sender_names[(str(sr["sender_id"]), cid)] = str(sr["sender_name"])
finally:
    con.close()

if dry_run:
    print(json.dumps({
        "ok": True,
        "dry_run": True,
        "feed_chats": len(ordered_cids),
        "lagging_total": len(candidates),
        "selected": selected,
        "api_calls": api_calls,
    }, ensure_ascii=False))
    sys.exit(0)

st = Storage()
new_empty_positions = {}
synced_details = []
total_pulled = 0
total_inserted = 0
total_updated = 0
rate_limited = False
errors = []

for idx, item in enumerate(selected):
    if idx > 0:
        time.sleep(0.15)
    cid = item["chat_id"]
    positions = item["positions"]
    ctype = item["chat_type"]
    cname = item["chat_name"]
    try:
        msgs = client.pull_history(cid, positions, save_storage=None)
        api_calls += 1
    except requests.HTTPError as e:
        status = getattr(e.response, "status_code", 0)
        errors.append(f"{cid}:http_{status}")
        if status == 429:
            rate_limited = True
            break
        continue
    except Exception as e:
        errors.append(f"{cid}:{str(e)[:120]}")
        continue

    # Check which msg_ids already exist in DB to separate truly new inserts from in-place position updates
    con_check = sqlite3.connect(db_ro_uri, uri=True, timeout=5.0)
    try:
        existing_mids = {
            str(r[0])
            for r in con_check.execute("SELECT msg_id FROM messages WHERE chat_id = ?", (cid,)).fetchall()
        }
    finally:
        con_check.close()

    returned_pos = set()
    chat_inserted = 0
    chat_updated = 0
    total_pulled += len(msgs)
    for m in msgs:
        pos_val = int(m.get("position") or 0)
        if pos_val > 0:
            returned_pos.add(pos_val)
        mid = str(m.get("msg_id") or "")
        fid = str(m.get("from_id") or "")
        is_own = bool(auth.user_id and fid == str(auth.user_id))
        sname = local_sender_names.get((fid, cid), "")
        if not sname and fid:
            sname = client.get_user_name(fid, cid) or ""
            api_calls += 1
            if sname:
                local_sender_names[(fid, cid)] = sname
        eff_cname = cname
        if not eff_cname and ctype == 1 and not is_own and sname:
            eff_cname = sname
            cname = sname
            try:
                st.update_chat_name(cid, sname, 1)
            except Exception:
                pass
        existed = mid in existing_mids
        saved = st.save_message(
            m,
            sender_name=sname,
            chat_name=eff_cname,
            direction="out" if is_own else "in",
        )
        if saved:
            if existed:
                chat_updated += 1
                total_updated += 1
            else:
                chat_inserted += 1
                total_inserted += 1
                existing_mids.add(mid)

    # Record positions that Feishu did not return (recalled/deleted/invisible) so we don't re-pull them in a loop
    missing_returned = [p for p in positions if p not in returned_pos]
    for p in missing_returned:
        new_empty_positions[f"{cid}:{p}"] = int(now)

    synced_details.append({
        "chat_id": cid,
        "chat_name": cname,
        "reasons": item["reasons"],
        "requested_positions": positions,
        "pulled": len(msgs),
        "inserted": chat_inserted,
        "updated": chat_updated,
        "empty_slots": missing_returned,
    })

print(json.dumps({
    "ok": not rate_limited,
    "rate_limited": rate_limited,
    "feed_chats": len(ordered_cids),
    "lagging_total": len(candidates),
    "synced_chats": len(synced_details),
    "total_pulled": total_pulled,
    "total_inserted": total_inserted,
    "total_updated": total_updated,
    "api_calls": api_calls,
    "new_empty_positions": new_empty_positions,
    "details": synced_details,
    "errors": errors,
}, ensure_ascii=False))
"""


def _load_empty_positions_cache(state_file: Optional[Path], ttl_secs: int = 86400) -> Dict[str, int]:
    if state_file is None or not state_file.is_file():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        raw = data.get("empty_positions") if isinstance(data, dict) else {}
        if not isinstance(raw, dict):
            return {}
        now = time.time()
        return {
            str(k): int(v)
            for k, v in raw.items()
            if isinstance(v, (int, float)) and (now - float(v)) <= ttl_secs
        }
    except Exception:
        return {}


def _save_empty_positions_cache(
    state_file: Optional[Path],
    cache: Dict[str, int],
    max_entries: int = 500,
) -> None:
    if state_file is None:
        return
    try:
        items = sorted(cache.items(), key=lambda kv: int(kv[1]), reverse=True)[:max_entries]
        platform_compat.atomic_write_text(
            state_file,
            json.dumps(
                {
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                    "empty_positions": {k: int(v) for k, v in items},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
    except Exception:
        pass


def sync_active_chats(
    cfg: EnvConfig,
    *,
    feed_count: int = 40,
    max_chats: int = 6,
    max_positions_per_chat: int = 20,
    max_age_secs: int = 3600,
    ignore_chat_ids: Optional[List[str]] = None,
    priority_chat_ids: Optional[List[str]] = None,
    detect_interior_gaps: bool = True,
    gap_window_positions: int = 10,
    gap_active_window_secs: int = 1800,
    state_file: Optional[Path] = None,
    dry_run: bool = False,
    timeout: int = 45,
) -> Dict[str, Any]:
    """Pull active feed once and incrementally backfill any lagging/gapped chats into messages.db."""
    if not cfg.db_path.is_file():
        return {"ok": False, "error": f"messages.db not found at {cfg.db_path}"}

    empty_cache = _load_empty_positions_cache(state_file)
    payload = {
        "db_path": str(cfg.db_path),
        "feed_count": int(feed_count),
        "max_chats": int(max_chats),
        "max_positions_per_chat": int(max_positions_per_chat),
        "max_age_secs": int(max_age_secs),
        "ignore_chat_ids": list(ignore_chat_ids or []),
        "priority_chat_ids": list(priority_chat_ids or []),
        "detect_interior_gaps": bool(detect_interior_gaps),
        "gap_window_positions": int(gap_window_positions),
        "gap_active_window_secs": int(gap_active_window_secs),
        "empty_positions": empty_cache,
        "dry_run": bool(dry_run),
    }
    try:
        rc, out, err = run_larkx_py(cfg, SYNC_ACTIVE_LARKX_PY, payload=payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"sync_active_timeout({timeout}s)"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

    if rc != 0 or not out.strip():
        return {"ok": False, "error": (err or out or f"rc={rc}").strip()[:300]}

    try:
        res = json.loads(out.strip().splitlines()[-1])
    except Exception as e:
        return {"ok": False, "error": f"json_decode:{e}", "raw": out.strip()[-300:]}

    if not dry_run and isinstance(res.get("new_empty_positions"), dict) and res["new_empty_positions"]:
        empty_cache.update({str(k): int(v) for k, v in res["new_empty_positions"].items()})
        _save_empty_positions_cache(state_file, empty_cache)

    return res


SYNC_REACTIONS_LARKX_PY = r"""
import json, os, sqlite3, sys, time
from pathlib import Path
from larkx.auth import AuthExpired, LarkAuth
from larkx.client import LarkClient
from larkx.storage import Storage

payload = json.loads(sys.stdin.read())
db_path = Path(payload["db_path"]).resolve()
lookback_secs = max(60, int(payload.get("lookback_secs") or 86400))
max_messages = max(1, min(100, int(payload.get("max_messages") or 30)))
ignore_chat_ids = {str(x) for x in (payload.get("ignore_chat_ids") or []) if str(x).strip()}
bot_ids = {str(x) for x in (payload.get("bot_numeric_ids") or []) if str(x).strip()}
owner_dm_chats = {str(x) for x in (payload.get("owner_dm_chat_ids") or []) if str(x).strip()}
dry_run = bool(payload.get("dry_run"))

now_s = int(time.time())
cutoff_s = now_s - lookback_secs

# Select candidate recent messages:
# 1) All recent outgoing P2P/group messages (our own / AI replies)
# 2) Recent bot-authored messages in owner_bot_dm or groups (for quick approval reactions)
con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
con.row_factory = sqlite3.Row
try:
    rows = con.execute(
        '''
        SELECT id, msg_id, chat_id, chat_name, chat_type, sender_id, sender_name, direction, create_time
        FROM messages
        WHERE msg_id IS NOT NULL AND msg_id != ''
          AND (
              (create_time >= ? AND create_time < 10000000000)
              OR (create_time >= ? AND create_time >= 10000000000)
          )
        ORDER BY id DESC
        LIMIT 300
        ''',
        (cutoff_s, cutoff_s * 1000),
    ).fetchall()
finally:
    con.close()

candidates = []
meta_by_mid = {}
for r in rows:
    cid = str(r["chat_id"] or "").strip()
    mid = str(r["msg_id"] or "").strip()
    if not cid or not mid or cid in ignore_chat_ids or mid in meta_by_mid:
        continue
    direction = str(r["direction"] or "").lower()
    sid = str(r["sender_id"] or "").strip()
    ctype = int(r["chat_type"] or 0)
    is_target = (
        direction == "out"
        or sid in bot_ids
        or cid in owner_dm_chats
    )
    if not is_target:
        continue
    meta_by_mid[mid] = {
        "chat_id": cid,
        "chat_name": str(r["chat_name"] or ""),
        "chat_type": ctype,
    }
    candidates.append(mid)
    if len(candidates) >= max_messages:
        break

if not candidates:
    print(json.dumps({"ok": True, "checked_messages": 0, "inserted": 0, "api_calls": 0}, ensure_ascii=False))
    sys.exit(0)

try:
    auth = LarkAuth()
    client = LarkClient(auth)
except AuthExpired as e:
    print(json.dumps({"ok": False, "auth_expired": True, "error": str(e)}, ensure_ascii=False))
    sys.exit(0)
except Exception as e:
    print(json.dumps({"ok": False, "error": f"init:{e}"}, ensure_ascii=False))
    sys.exit(0)

st = Storage()
api_calls = 0
inserted = 0
rate_limited = False
errors = []
name_cache = {}
my_uid = str(auth.user_id or "")

try:
    api_calls += 1
    revs = client.pull_reactions(candidates)
except Exception as e:
    es = str(e)
    if "429" in es or "rate" in es.lower() or "too many" in es.lower():
        rate_limited = True
    print(json.dumps({"ok": False, "rate_limited": rate_limited, "error": es, "api_calls": api_calls}, ensure_ascii=False))
    sys.exit(0)

for rev in revs:
    mid = str(rev.get("msg_id") or "").strip()
    op_id = str(rev.get("operator_id") or "").strip()
    meta = meta_by_mid.get(mid) or {}
    cid = meta.get("chat_id", "")
    cname = meta.get("chat_name", "")
    ctype = int(meta.get("chat_type") or 0)
    op_name = ""
    if op_id:
        if op_id == my_uid:
            op_name = os.environ.get("FEISHU_AVATAR_OWNER_NAME", "").strip() or "Owner"
        else:
            ok_key = (op_id, cid)
            if ok_key not in name_cache and cid:
                try:
                    name_cache[ok_key] = client.get_user_name(op_id, cid) or ""
                except Exception:
                    name_cache[ok_key] = ""
            op_name = name_cache.get(ok_key) or ""
            if not cname and ctype == 1 and op_name:
                cname = op_name
    if not dry_run:
        try:
            if st.save_reaction(rev, chat_id=cid, chat_name=cname, chat_type=ctype, operator_name=op_name, source="backfill"):
                inserted += 1
        except Exception as e:
            errors.append(f"save({mid}):{e}")

print(json.dumps({
    "ok": True,
    "checked_messages": len(candidates),
    "fetched_reactions": len(revs),
    "inserted": inserted,
    "api_calls": api_calls,
    "rate_limited": rate_limited,
    "errors": errors,
}, ensure_ascii=False))
"""


def sync_recent_reactions(
    cfg: EnvConfig,
    *,
    lookback_secs: int = 86400,
    max_messages: int = 30,
    ignore_chat_ids: Optional[List[str]] = None,
    bot_numeric_ids: Optional[List[str]] = None,
    owner_dm_chat_ids: Optional[List[str]] = None,
    dry_run: bool = False,
    timeout: int = 30,
) -> Dict[str, Any]:
    """Batch-poll reactions for recent outgoing/bot messages as a low-frequency fallback to WS push."""
    if not cfg.db_path.is_file():
        return {"ok": False, "error": f"messages.db not found at {cfg.db_path}"}

    payload = {
        "db_path": str(cfg.db_path),
        "lookback_secs": int(lookback_secs),
        "max_messages": int(max_messages),
        "ignore_chat_ids": list(ignore_chat_ids or []),
        "bot_numeric_ids": list(bot_numeric_ids or []),
        "owner_dm_chat_ids": list(owner_dm_chat_ids or []),
        "dry_run": bool(dry_run),
    }
    try:
        rc, out, err = run_larkx_py(cfg, SYNC_REACTIONS_LARKX_PY, payload=payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"sync_reactions_timeout({timeout}s)"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

    if rc != 0 or not out.strip():
        return {"ok": False, "error": (err or out or f"rc={rc}").strip()[:300]}

    try:
        return json.loads(out.strip().splitlines()[-1])
    except Exception as e:
        return {"ok": False, "error": f"json_decode:{e}", "raw": out.strip()[-300:]}


def cmd_sync_active(cfg: EnvConfig, args: argparse.Namespace) -> int:
    state_file = Path(args.state_file).expanduser().resolve() if args.state_file else None
    res = sync_active_chats(
        cfg,
        feed_count=args.feed_count,
        max_chats=args.max_chats,
        max_positions_per_chat=args.max_positions,
        max_age_secs=args.max_age_secs,
        ignore_chat_ids=_parse_csv_arg(args.ignore_chat_id),
        priority_chat_ids=_parse_csv_arg(args.priority_chat_id),
        detect_interior_gaps=not args.no_interior_gaps,
        gap_window_positions=args.gap_window,
        state_file=state_file,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


# ---------------------------------------------------------------------------
# Subcommand: download-media
# ---------------------------------------------------------------------------
DOWNLOAD_MEDIA_PY = r"""
import json, mimetypes, os, re, sqlite3, sys
from pathlib import Path
from larkx.auth import LarkAuth
from larkx.client import LarkClient
from larkx.media import download, extract_resource_key, message_resource_url
from larkx.proto import proto_pb2 as P

req = json.loads(sys.stdin.read())
db_path = Path(req["db_path"]).resolve()
msg_id = req.get("msg_id")
db_id = req.get("db_id")
out_dir = Path(req["out_dir"])
prefix = req.get("prefix") or ""
max_files = int(req.get("max_files") or 0)
max_bytes = int(req.get("max_bytes") or 0)

con = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
con.row_factory = sqlite3.Row
if db_id is not None:
    row = con.execute("SELECT * FROM messages WHERE id = ?", (int(db_id),)).fetchone()
else:
    row = con.execute("SELECT * FROM messages WHERE msg_id = ? ORDER BY id DESC LIMIT 1", (str(msg_id),)).fetchone()
con.close()

if not row:
    print(json.dumps({"ok": False, "error": "message not found in local messages.db"}, ensure_ascii=False))
    sys.exit(1)

def parse_wire_img_keys(buf: bytes, depth: int = 0):
    if depth > 4 or not buf:
        return []
    keys = []
    i = 0
    n = len(buf)
    while i < n:
        shift = 0
        tag = 0
        while i < n:
            v = buf[i]; i += 1
            tag |= (v & 0x7F) << shift
            if not (v & 0x80):
                break
            shift += 7
            if shift > 35:
                return keys
        wt = tag & 7
        if wt == 0:
            while i < n and (buf[i] & 0x80):
                i += 1
            i += 1
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        elif wt == 2:
            shift = 0
            ln = 0
            while i < n:
                v = buf[i]; i += 1
                ln |= (v & 0x7F) << shift
                if not (v & 0x80):
                    break
                shift += 7
                if shift > 35:
                    return keys
            if ln < 0 or i + ln > n:
                break
            chunk = buf[i:i+ln]
            i += ln
            try:
                s = chunk.decode("utf-8")
                if re.fullmatch(r"img_[A-Za-z0-9_-]{8,}", s):
                    keys.append(s)
                    continue
            except Exception:
                pass
            if len(chunk) > 8:
                keys.extend(parse_wire_img_keys(chunk, depth + 1))
        else:
            break
    return keys

def ext_from_ct(ct: str, fallback: str = ".bin") -> str:
    base = (ct or "").split(";")[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "application/pdf": ".pdf",
    }
    if base in mapping:
        return mapping[base]
    guessed = mimetypes.guess_extension(base) if base else None
    return guessed or fallback

auth = LarkAuth()
auth.require_valid()
file_host = auth.region.file_host

keys = []
orig_name = ""
mtype = int(row["msg_type"] or 0)
cdata = json.loads(row["content_data"]) if row["content_data"] else {}

if mtype == 2:  # POST (rich text with possible inline images)
    pos = int(row["position"] or 0)
    if pos <= 0:
        print(json.dumps({"ok": False, "error": "POST message has no position in DB; run recent --sync first"}, ensure_ascii=False))
        sys.exit(1)
    client = LarkClient(auth)
    resp = client.api("messages.PullMessagesByPositionsRequest", {"chatId": str(row["chat_id"]), "positions": [pos]})
    msgs = (resp or {}).get("messages") or {}
    entry = msgs.get(pos) or msgs.get(str(pos)) or (next(iter(msgs.values())) if msgs else None)
    if not entry or not entry.get("content"):
        print(json.dumps({"ok": False, "error": "failed to pull raw POST content from Feishu gateway"}, ensure_ascii=False))
        sys.exit(1)
    pc = P.PostContent()
    pc.ParseFromString(entry["content"])
    ordered_eids = list(pc.richText.imageIds)
    if not ordered_eids:
        ordered_eids = [eid for eid, el in pc.richText.elements.dictionary.items() if el.tag == 2]
    seen = set()
    for eid in ordered_eids:
        el = pc.richText.elements.dictionary.get(eid)
        if not el or not el.property:
            continue
        for k in parse_wire_img_keys(el.property):
            if k not in seen:
                seen.add(k)
                keys.append(k)
else:
    k = extract_resource_key(mtype, cdata)
    if k:
        keys.append(k)
    orig_name = str(cdata.get("name") or "")

if not keys:
    print(json.dumps({"ok": False, "error": f"no downloadable media found in message {row['msg_id']} (type={row['msg_type_name']})"}, ensure_ascii=False))
    sys.exit(1)

if max_files > 0 and len(keys) > max_files:
    keys = keys[:max_files]

out_dir.mkdir(parents=True, exist_ok=True)
files = []
for idx, key in enumerate(keys, 1):
    url = message_resource_url(str(row["msg_id"]), key, str(row["chat_id"]), host=file_host)
    tmp_path = out_dir / f".tmp_{row['msg_id']}_{idx}"
    dl_kwargs = {"max_bytes": max_bytes} if max_bytes > 0 else {}
    saved_tmp, ct, nbytes = download(auth, url, str(tmp_path), **dl_kwargs)
    if orig_name and len(keys) == 1:
        safe_orig = re.sub(r"[^A-Za-z0-9._一-鿿-]+", "_", orig_name)
        final_name = f"{prefix}{row['msg_id']}_{safe_orig}"
    else:
        ext = ext_from_ct(ct, ".png" if key.startswith("img_") else ".bin")
        final_name = f"{prefix}{row['msg_id']}_{idx}{ext}"
    final_path = out_dir / final_name
    os.replace(saved_tmp, final_path)
    files.append({"path": str(final_path), "key": key, "content_type": ct, "bytes": nbytes})

print(json.dumps({"ok": True, "msg_id": str(row["msg_id"]), "chat_id": str(row["chat_id"]), "msg_type": row["msg_type_name"], "files": files}, ensure_ascii=False, indent=2))
"""


def cmd_download_media(cfg: EnvConfig, args: argparse.Namespace) -> int:
    if not args.msg_id and args.db_id is None:
        print("Error: specify --msg-id <numeric_msg_id> or --db-id <sqlite_row_id>", file=sys.stderr)
        return 1
    rc, out, err = run_larkx_py(
        cfg,
        DOWNLOAD_MEDIA_PY,
        payload={
            "db_path": str(cfg.db_path),
            "msg_id": args.msg_id,
            "db_id": args.db_id,
            "out_dir": str(Path(args.out_dir).expanduser().resolve()),
            "prefix": args.prefix or "",
        },
        timeout=90,
    )
    if out.strip():
        print(out.strip())
    if rc != 0:
        if err.strip():
            print(err.strip(), file=sys.stderr)
        return rc
    return 0


# ---------------------------------------------------------------------------
# Subcommand: send
# ---------------------------------------------------------------------------
SEND_LARKX_PY = r"""
import json, sys
from datetime import datetime
from larkx.auth import LarkAuth
from larkx.client import LarkClient
from larkx.proto import builders, gateway, proto_pb2 as P
from larkx.proto.ids import generate_long_request_id, generate_request_cid
from larkx.storage import Storage

req = json.loads(sys.stdin.read())
chat_id = str(req["chat_id"])
text = req["text"]
root_id = req.get("root_id") or None
quote_id = req.get("quote_id") or None
effective_root_id = req.get("effective_root_id") or root_id or quote_id or None
effective_parent_id = req.get("effective_parent_id") or quote_id or root_id or None
reply_in_thread = bool(req.get("reply_in_thread"))
raw_mentions = req.get("mentions") or []
format_mode = req.get("format") or "auto"
title = req.get("title") or None
scripts_dir = req.get("scripts_dir") or ""
if scripts_dir and scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)
import richtext_md

use_rich = (
    format_mode == "rich"
    or (format_mode == "auto" and richtext_md.has_rich_markdown(text, title))
)

auth = LarkAuth()
client = LarkClient(auth)

resolved_mentions = []
seen_uids = set()
for m in raw_mentions:
    uid = str((m or {}).get("user_id") or "").strip()
    if not uid or uid in seen_uids:
        continue
    seen_uids.add(uid)
    name = str((m or {}).get("name") or "").strip().lstrip("@")
    if not name:
        try:
            name = (client.get_user_name(uid, chat_id) or "").strip()
        except Exception:
            name = ""
    resolved_mentions.append({"user_id": uid, "name": name or uid})

saved_msg_type = 4
saved_msg_type_name = "TEXT"
saved_content = text

if use_rich:
    # Use official proto2 lark.messages.PutMessageRequest so empty `property=b""`
    # on container RichTextElements (P/UL/OL/LI/H1-H3/QUOTE/CODE/HR) and
    # `atUserIdList` (field 14) are serialized cleanly on wire.
    cmd_id, pm_cls, _ = gateway.resolve_cmd("messages.PutMessageRequest")
    pm = pm_cls()
    pm.type = 2  # POST (native Feishu RichText)
    pm.chatId = str(chat_id)
    pm.cid = generate_request_cid()
    pm.isNotified = 1
    pm.version = 1
    if effective_root_id:
        pm.rootId = str(effective_root_id)
    if effective_parent_id:
        pm.parentId = str(effective_parent_id)
    if reply_in_thread and effective_root_id and not client.is_thread_chat(chat_id):
        pm.isReplyInThread = True
    for m in resolved_mentions:
        if m["user_id"].isdigit():
            pm.atUserIdList.append(int(m["user_id"]))
    inner_text = richtext_md.build_post_richtext(
        P, generate_request_cid, pm.content, text, title=title, mentions=resolved_mentions
    )
    pkt = builders.wrap_packet(cmd_id, pm, generate_long_request_id())
    try:
        content = client._gateway_post(pkt)
        msg_id = builders.decode_put_message_response(content)
    except Exception as e:
        print(json.dumps({"ok": False, "backend": "larkx", "format": "rich", "chat_id": chat_id, "root_id": effective_root_id, "quote_id": effective_parent_id, "reply_in_thread": reply_in_thread, "mentions": resolved_mentions, "error": str(e)}, ensure_ascii=False))
        sys.exit(1)
    saved_msg_type = 2
    saved_msg_type_name = "POST"
    saved_content = f"[富文本] {inner_text}".strip()
elif not effective_root_id and not effective_parent_id and not resolved_mentions:
    msg_id = client.send_msg(text, chat_id)
else:
    # Use official proto2 PutMessageRequest for TEXT replies with quote/root/mentions
    # so Feishu preserves both main-chat quote bubbles (rootId+parentId, isReplyInThread=False),
    # topic replies (rootId+parentId, isReplyInThread=True), and native @mentions (TAG_AT + atIds + atUserIdList).
    cmd_id, pm_cls, _ = gateway.resolve_cmd("messages.PutMessageRequest")
    pm = pm_cls()
    pm.type = 4
    pm.chatId = str(chat_id)
    pm.cid = generate_request_cid()
    pm.isNotified = 1
    pm.version = 1
    if effective_root_id:
        pm.rootId = str(effective_root_id)
    if effective_parent_id:
        pm.parentId = str(effective_parent_id)
    if reply_in_thread and effective_root_id and not client.is_thread_chat(chat_id):
        pm.isReplyInThread = True
    body_text = text
    mention_prefix = ""
    if resolved_mentions:
        body_text = richtext_md._strip_leading_plain_mentions(body_text, resolved_mentions)
        at_parts = []
        for idx, m in enumerate(resolved_mentions):
            if m["user_id"].isdigit():
                pm.atUserIdList.append(int(m["user_id"]))
            at_eid = generate_request_cid()
            ap = P.AtProperty()
            ap.userId = m["user_id"]
            disp = m["name"] if m["name"].startswith("@") else f"@{m['name']}"
            ap.content = disp
            el = pm.content.richText.elements.dictionary[at_eid]
            el.tag = 5  # TAG_AT
            el.property = ap.SerializeToString()
            pm.content.richText.elementIds.append(at_eid)
            pm.content.richText.atIds.append(at_eid)
            at_parts.append(disp)
            if idx < len(resolved_mentions) - 1:
                sp_eid = generate_request_cid()
                tp_sp = P.TextProperty()
                tp_sp.content = " "
                sp_el = pm.content.richText.elements.dictionary[sp_eid]
                sp_el.tag = 1
                sp_el.property = tp_sp.SerializeToString()
                pm.content.richText.elementIds.append(sp_eid)
        mention_prefix = " ".join(at_parts) + " "
        body_text = " " + body_text if body_text and not body_text.startswith(" ") else body_text
    txt_eid = generate_request_cid()
    tp = P.TextProperty()
    tp.content = str(body_text)
    txt_el = pm.content.richText.elements.dictionary[txt_eid]
    txt_el.tag = 1
    txt_el.property = tp.SerializeToString()
    pm.content.richText.elementIds.append(txt_eid)
    full_inner = (mention_prefix + body_text.lstrip(" ")).strip() if mention_prefix else str(text)
    pm.content.richText.innerText = full_inner
    saved_content = full_inner
    pkt = builders.wrap_packet(cmd_id, pm, generate_long_request_id())
    try:
        content = client._gateway_post(pkt)
        msg_id = builders.decode_put_message_response(content)
    except Exception as e:
        print(json.dumps({"ok": False, "backend": "larkx", "format": "plain", "chat_id": chat_id, "root_id": effective_root_id, "quote_id": effective_parent_id, "reply_in_thread": reply_in_thread, "mentions": resolved_mentions, "error": str(e)}, ensure_ascii=False))
        sys.exit(1)

if not msg_id:
    print(json.dumps({"ok": False, "backend": "larkx", "format": "rich" if use_rich else "plain", "chat_id": chat_id, "root_id": effective_root_id, "quote_id": effective_parent_id, "error": "send_msg returned empty msg_id"}, ensure_ascii=False))
    sys.exit(1)

ai_sent_file = req.get("ai_sent_ids_file") or ""
if ai_sent_file:
    try:
        from pathlib import Path as _P
        _p = _P(ai_sent_file)
        _p.parent.mkdir(parents=True, exist_ok=True)
        with open(_p, "a", encoding="utf-8") as _f:
            _f.write(f"{msg_id}\n")
    except Exception:
        pass

st = Storage()
st.save_message(
    {
        "msg_id": msg_id,
        "chat_id": chat_id,
        "chat_type": 0,
        "scope": "topic" if reply_in_thread else "chat",
        "anchor": effective_root_id or effective_parent_id or "",
        "root_id": effective_root_id or "",
        "parent_id": effective_parent_id or "",
        "from_id": client.auth.user_id,
        "msg_type": saved_msg_type,
        "msg_type_name": saved_msg_type_name,
        "content": saved_content,
        "create_time": int(datetime.now().timestamp()),
    },
    sender_name="我",
    direction="out",
)
print(json.dumps({"ok": True, "backend": "larkx", "format": "rich" if use_rich else "plain", "msg_type": saved_msg_type_name, "chat_id": chat_id, "root_id": effective_root_id, "quote_id": effective_parent_id, "reply_in_thread": reply_in_thread, "mentions": resolved_mentions, "msg_id": str(msg_id)}, ensure_ascii=False))
"""


def _read_text_input(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if args.text_file:
        return Path(args.text_file).expanduser().read_text(encoding="utf-8")
    if args.text_stdin:
        return sys.stdin.read()
    raise ValueError("One of --text, --text-file, or --text-stdin is required.")


def _resolve_quote_and_mentions(
    cfg: EnvConfig,
    chat_id: str,
    root_id: Optional[str],
    quote_id: Optional[str],
    at_args: Optional[List[str]],
    no_auto_at: bool,
) -> Tuple[Optional[str], Optional[str], bool, List[Dict[str, str]]]:
    """Resolve effective (rootId, parentId, reply_in_thread, mentions) from local DB + CLI args.

    Feishu requires BOTH `rootId` AND `parentId` to render a quote bubble (omitting `rootId`
    causes Feishu to silently ignore `parentId`). For main-chat quote replies, `isReplyInThread`
    must remain False; only topic replies (`--root`) set `isReplyInThread = True`.
    In group/topic chats (chat_type in (2, 3)), quoting a message automatically `@mentions` its
    sender unless `--no-auto-at` is specified.
    """
    my_uid = cfg.my_user_id()
    quoted_row = None
    chat_type = 0
    mentions: List[Dict[str, str]] = []
    seen_uids = set()

    con = open_ro_db(cfg.db_path) if cfg.db_path.is_file() else None
    try:
        if con is not None:
            if quote_id:
                quoted_row = con.execute(
                    "SELECT chat_type, root_id, parent_id, sender_id, sender_name FROM messages WHERE msg_id = ? LIMIT 1",
                    (str(quote_id),),
                ).fetchone()
            if quoted_row is not None:
                chat_type = int(quoted_row["chat_type"] or 0)
            elif chat_id:
                crow = con.execute(
                    "SELECT chat_type FROM messages WHERE chat_id = ? AND chat_type > 0 ORDER BY id DESC LIMIT 1",
                    (str(chat_id),),
                ).fetchone()
                if crow is not None:
                    chat_type = int(crow["chat_type"] or 0)

            # Parse explicit --at user_id[:DisplayName] arguments
            for raw in (at_args or []):
                item = str(raw).strip()
                if not item:
                    continue
                if ":" in item:
                    uid, name = item.split(":", 1)
                    uid, name = uid.strip(), name.strip().lstrip("@")
                else:
                    uid, name = item, ""
                if not uid or uid in seen_uids:
                    continue
                if not name:
                    nrow = con.execute(
                        "SELECT sender_name FROM messages WHERE sender_id = ? AND sender_name != '' AND sender_name != '我' ORDER BY id DESC LIMIT 1",
                        (uid,),
                    ).fetchone()
                    if nrow is not None:
                        name = str(nrow["sender_name"]).strip()
                seen_uids.add(uid)
                mentions.append({"user_id": uid, "name": name})
        else:
            for raw in (at_args or []):
                item = str(raw).strip()
                if not item:
                    continue
                uid, name = (item.split(":", 1) if ":" in item else (item, ""))
                uid, name = uid.strip(), name.strip().lstrip("@")
                if uid and uid not in seen_uids:
                    seen_uids.add(uid)
                    mentions.append({"user_id": uid, "name": name})
    finally:
        if con is not None:
            con.close()

    # Auto-mention quoted sender in group/topic chats (unless opted out or quoting self)
    if (
        not no_auto_at
        and quoted_row is not None
        and chat_type in (2, 3)
        and quoted_row["sender_id"]
    ):
        q_uid = str(quoted_row["sender_id"]).strip()
        q_name = str(quoted_row["sender_name"] or "").strip()
        if q_uid and q_uid != my_uid and q_uid not in seen_uids:
            seen_uids.add(q_uid)
            mentions.insert(0, {"user_id": q_uid, "name": q_name})

    if root_id:
        effective_root_id = str(root_id)
        effective_parent_id = str(quote_id or root_id)
        reply_in_thread = True
    elif quote_id:
        q_root = str(quoted_row["root_id"]).strip() if (quoted_row is not None and quoted_row["root_id"]) else ""
        effective_root_id = q_root or str(quote_id)
        effective_parent_id = str(quote_id)
        reply_in_thread = False
    else:
        effective_root_id = None
        effective_parent_id = None
        reply_in_thread = False

    return effective_root_id, effective_parent_id, reply_in_thread, mentions


AI_SENT_IDS_FILE = avatar_paths.get_state_dir() / "ai_sent_msg_ids.txt"


def _load_ai_sent_ids() -> set:
    if not AI_SENT_IDS_FILE.is_file():
        return set()
    try:
        return {
            line.strip()
            for line in AI_SENT_IDS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        }
    except OSError:
        return set()


def _record_ai_sent_id(msg_id: str) -> None:
    mid = str(msg_id or "").strip()
    if not mid:
        return
    try:
        AI_SENT_IDS_FILE.parent.mkdir(parents=True, exist_ok=True)
        existing = []
        if AI_SENT_IDS_FILE.is_file():
            existing = [
                line.strip()
                for line in AI_SENT_IDS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
        if mid not in existing:
            existing.append(mid)
        if len(existing) > 2000:
            existing = existing[-2000:]
        platform_compat.atomic_write_text(AI_SENT_IDS_FILE, "\n".join(existing) + "\n")
    except OSError:
        pass


_OWNER_AI_PREFIX_GUARD_RE = re.compile(
    r"^(?:@(?!ai(?![A-Za-z0-9./_-]))\S+\s+)*@?ai(?![A-Za-z0-9./_-])",
    re.IGNORECASE,
)
DEFAULT_BOT_SENDER_IDS: Set[str] = set()
DEFAULT_BOT_SENDER_NAMES: Set[str] = set()


def _is_owner_summon_for_guard(text: str, bot_names: Optional[Set[str]] = None) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    if _OWNER_AI_PREFIX_GUARD_RE.search(raw):
        return True
    for nm in (bot_names or set()):
        if nm and f"@{nm}" in raw:
            return True
    return False


def _norm_epoch_secs(val: Any) -> float:
    """Normalize unix timestamp (seconds, milliseconds, or nanoseconds) to float seconds without truncating ms."""
    if val is None or val == "":
        return 0.0
    try:
        ts = float(val)
    except (TypeError, ValueError):
        return 0.0
    if ts > 1e14:  # nanoseconds -> seconds
        ts /= 1_000_000_000.0
    elif ts > 1e11:  # milliseconds -> seconds
        ts /= 1000.0
    return ts if ts > 0.0 else 0.0


def _check_owner_live_chat_guard(
    cfg: EnvConfig,
    chat_id: str,
    quote_id: Optional[str],
    effective_root_id: Optional[str],
    reply_in_thread: bool,
    live_guard_secs: int,
    reply_to_msg_id: Optional[str] = None,
    bot_sender_ids: Optional[Set[str]] = None,
    bot_sender_names: Optional[Set[str]] = None,
    *,
    only_block_after_message: bool = True,
    after_ts: Optional[float] = None,
    after_msg_id: Optional[str] = None,
    after_db_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Pre-send hard guard against interrupting the owner's live manual chat.

    Checks `messages.db` at send time for any human-sent (`direction='out'` and NOT
    recorded in `AI_SENT_IDS_FILE`) reply in a P2P chat (or same topic/quote in group chats).

    When `only_block_after_message=True` (default) and a target message reference is available
    (`reply_to_msg_id` / `quote_id` / `after_msg_id` / `after_db_id` / `after_ts`):
    - Compares exact float-second timestamps first (preserving millisecond precision so out-of-order
      SQLite row IDs never invert ordering within the same second).
    - Breaks exact timestamp ties (`owner_ts == ref_ts`) by numeric Feishu msg_id, then DB row ID,
      or conservatively blocks when only `after_ts` is supplied (excluding identical `msg_id`).
    - When explicit `after_ts` is strictly newer than the DB timestamp of `reply_to_msg_id` (e.g. a
      colleague reacting to an older message), `after_ts` takes precedence and the older message's
      ID/row ID is NOT used as the trigger reference.
    - Falls back to the pure `live_guard_secs` recency window only when no target message reference
      is provided (or when `only_block_after_message=False`).

    In multi-turn AI/bot topics:
    - Owner messages that explicitly summon AI/bot (`@BotName` / leading `ai`) are NOT
      treated as manual human takeover.
    - When replying directly to an owner message (`q_direction == 'out'`), that target
      message itself does not block its own reply (only a *newer* manual owner message blocks).
    - An earlier owner message inside a topic that AI/bot has ALREADY replied after
      (`latest_ai_topic_id > r_id` and `q_db_id > r_id`) does not falsely block a later
      colleague follow-up in that topic.
    """
    if not chat_id or not cfg.db_path.is_file() or live_guard_secs <= 0:
        return None
    ai_sent_ids = _load_ai_sent_ids()
    b_sids = bot_sender_ids if bot_sender_ids is not None else DEFAULT_BOT_SENDER_IDS
    b_snames = bot_sender_names if bot_sender_names is not None else DEFAULT_BOT_SENDER_NAMES
    now_ts = time.time()
    target_mid = str(after_msg_id or reply_to_msg_id or quote_id or "").strip() or None
    explicit_after_ts = _norm_epoch_secs(after_ts)
    con = open_ro_db(cfg.db_path)
    try:
        db_q_id: Optional[int] = None
        db_q_ts = 0.0
        q_direction = ""
        chat_type = 0
        if target_mid:
            qrow = con.execute(
                "SELECT id, chat_type, direction, create_time FROM messages WHERE msg_id = ? LIMIT 1",
                (target_mid,),
            ).fetchone()
            if qrow is not None:
                db_q_id = int(qrow["id"])
                chat_type = int(qrow["chat_type"] or 0)
                q_direction = str(qrow["direction"] or "").strip().lower()
                db_q_ts = _norm_epoch_secs(qrow["create_time"])
        if chat_type == 0:
            crow = con.execute(
                "SELECT chat_type FROM messages WHERE chat_id = ? AND chat_type > 0 ORDER BY id DESC LIMIT 1",
                (str(chat_id),),
            ).fetchone()
            if crow is not None:
                chat_type = int(crow["chat_type"] or 0)

        out_rows = con.execute(
            "SELECT id, msg_id, root_id, parent_id, sender_name, create_time, "
            "content, substr(replace(content, char(10), ' '), 1, 120) AS snippet "
            "FROM messages WHERE chat_id = ? AND direction = 'out' "
            "ORDER BY id DESC LIMIT 20",
            (str(chat_id),),
        ).fetchall()

        latest_ai_topic_id = 0
        if chat_type in (2, 3) and reply_in_thread and effective_root_id:
            topic_rows = con.execute(
                "SELECT id, msg_id, sender_id, sender_name, direction "
                "FROM messages WHERE chat_id = ? AND root_id = ? "
                "ORDER BY id DESC LIMIT 40",
                (str(chat_id), str(effective_root_id)),
            ).fetchall()
            for tr in topic_rows:
                tmid = str(tr["msg_id"] or "").strip()
                tsid = str(tr["sender_id"] or "").strip()
                tsname = str(tr["sender_name"] or "").strip()
                tdir = str(tr["direction"] or "").strip().lower()
                is_ai_or_bot = (
                    (tdir == "out" and (tsname == "我" or (tmid and tmid in ai_sent_ids)))
                    or (tsid and tsid in b_sids)
                    or (tsname and tsname in b_snames)
                )
                if is_ai_or_bot:
                    latest_ai_topic_id = int(tr["id"])
                    break
    finally:
        con.close()

    # Resolve effective trigger reference: explicit_after_ts strictly newer than the older
    # replied-to message (e.g. reaction action_time) MUST NOT be overwritten by db_q_ts,
    # and the older message's ID/row ID must not be treated as the trigger reference.
    explicit_after_db_id: Optional[int] = (
        int(after_db_id) if (after_db_id is not None and int(after_db_id) > 0) else None
    )
    if explicit_after_ts > 0.0 and db_q_ts > 0.0 and explicit_after_ts > db_q_ts:
        ref_ts = explicit_after_ts
        ref_mid: Optional[str] = None
        ref_db_id: Optional[int] = None
    elif explicit_after_ts > 0.0:
        ref_ts = max(explicit_after_ts, db_q_ts)
        if db_q_ts > 0.0:
            ref_mid = target_mid
            ref_db_id = db_q_id if db_q_id is not None else explicit_after_db_id
        else:
            ref_mid = target_mid if after_msg_id else (target_mid if db_q_id is not None else None)
            ref_db_id = db_q_id if db_q_id is not None else explicit_after_db_id
    else:
        ref_ts = db_q_ts
        ref_mid = target_mid
        ref_db_id = db_q_id if db_q_id is not None else explicit_after_db_id

    has_msg_ref = (ref_db_id is not None and ref_db_id > 0) or (ref_ts > 0.0) or bool(ref_mid)
    enforce_strict_after = bool(only_block_after_message) and has_msg_ref

    def _is_owner_after_target(r_id: int, r_mid: str, r_ts: float) -> bool:
        if ref_mid and r_mid == ref_mid:
            return False
        if r_ts > 0.0 and ref_ts > 0.0:
            if r_ts > ref_ts:
                return True
            if r_ts < ref_ts:
                return False
            # Exact timestamp tie: compare numeric Feishu msg_id first, then DB row ID.
            if ref_mid and r_mid.isdigit() and ref_mid.isdigit():
                return int(r_mid) > int(ref_mid)
            if ref_db_id is not None and ref_db_id > 0:
                return r_id > ref_db_id
            # Only after_ts supplied (no msg_id/db_id tie-breaker) and not the same message:
            # conservatively block same-timestamp owner messages to avoid interrupting live chat.
            return True
        if ref_mid and r_mid.isdigit() and ref_mid.isdigit():
            return int(r_mid) > int(ref_mid)
        if ref_db_id is not None and ref_db_id > 0:
            return r_id > ref_db_id
        return False

    blocking: List[Dict[str, Any]] = []
    for r in out_rows:
        mid = str(r["msg_id"] or "").strip()
        if not mid or mid in ai_sent_ids or str(r["sender_name"] or "").strip() == "我":
            continue
        r_id = int(r["id"])
        # Replying directly to an owner message should never be blocked by that exact message itself
        if target_mid and mid == target_mid and q_direction == "out":
            continue
        raw_content = str(r["content"] or "").strip()
        r_ts = _norm_epoch_secs(r["create_time"])
        r_root = str(r["root_id"] or "").strip()
        r_parent = str(r["parent_id"] or "").strip()
        age_secs = max(0, int(now_ts - r_ts)) if r_ts > 0.0 else 999999
        after_target = _is_owner_after_target(r_id, mid, r_ts)

        matched_reason = None
        if chat_type in (0, 1):  # P2P (or unknown)
            if after_target:
                matched_reason = "owner_replied_after_quoted_msg"
            elif (not enforce_strict_after) and age_secs <= live_guard_secs:
                matched_reason = f"owner_active_in_p2p_within_{live_guard_secs}s"
        else:  # GROUP / TOPIC_GROUP
            # An owner message explicitly summoning AI/bot is not a manual human takeover
            if _is_owner_summon_for_guard(raw_content, b_snames):
                continue
            if reply_in_thread and effective_root_id:
                if r_root == str(effective_root_id):
                    if after_target:
                        matched_reason = "owner_replied_in_same_topic"
                    elif (not enforce_strict_after) and age_secs <= live_guard_secs:
                        # Only block if AI/bot has NOT already replied after this owner turn
                        if not (latest_ai_topic_id > r_id and (ref_db_id is None or ref_db_id > r_id)):
                            matched_reason = "owner_replied_in_same_topic"
            else:
                same_target = (quote_id and r_parent == str(quote_id)) or (
                    effective_root_id and r_root == str(effective_root_id)
                )
                if same_target and (
                    after_target or ((not enforce_strict_after) and age_secs <= live_guard_secs)
                ):
                    matched_reason = "owner_replied_to_same_message"

        if matched_reason:
            blocking.append(
                {
                    "id": r_id,
                    "msg_id": mid,
                    "create_time": r_ts,
                    "time": format_ts(r_ts),
                    "age_secs": age_secs,
                    "reason": matched_reason,
                    "snippet": str(r["snippet"] or ""),
                }
            )

    if not blocking:
        return None
    return {
        "ok": False,
        "aborted": "live_chat_guard",
        "chat_id": str(chat_id),
        "chat_type": CHAT_TYPE_NAMES.get(chat_type, str(chat_type)),
        "quote_id": str(target_mid or ""),
        "reason": "Owner manually replied in this chat; aborting AI send to avoid interrupting live human chat.",
        "owner_messages": blocking[:5],
        "hint": "Stay silent unless the owner explicitly summoned AI (pass --force-after-owner only on owner_ai_summon).",
    }


def cmd_send(cfg: EnvConfig, args: argparse.Namespace) -> int:
    text = _read_text_input(args).rstrip("\n")
    if not text.strip():
        print("Error: message text is empty.", file=sys.stderr)
        return 1

    backend = args.backend
    if backend == "auto":
        backend = "larkx" if args.chat_id else "lark-cli"

    if backend == "larkx" and not args.chat_id:
        print("Error: --chat-id <numeric_id> is required for larkx backend.", file=sys.stderr)
        return 1
    if backend == "lark-cli" and not args.oc_chat_id:
        print("Error: --oc-chat-id <oc_...> is required for lark-cli backend.", file=sys.stderr)
        return 1

    target = args.chat_id if backend == "larkx" else args.oc_chat_id
    sha8 = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]

    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import richtext_md

    resolved_format = (
        "rich"
        if backend == "larkx"
        and (
            args.format == "rich"
            or (args.format == "auto" and richtext_md.has_rich_markdown(text, args.title))
        )
        else "plain"
    )

    effective_root_id, effective_parent_id, reply_in_thread, mentions = (
        _resolve_quote_and_mentions(
            cfg,
            str(args.chat_id or ""),
            args.root,
            args.quote,
            getattr(args, "at", None),
            bool(getattr(args, "no_auto_at", False)),
        )
        if backend == "larkx"
        else (args.root, args.quote, bool(args.root), [])
    )

    guard_block = None
    if backend == "larkx" and not getattr(args, "force_after_owner", False):
        guard_block = _check_owner_live_chat_guard(
            cfg,
            str(args.chat_id or ""),
            args.quote,
            effective_root_id,
            reply_in_thread,
            int(getattr(args, "live_guard_secs", 180)),
            reply_to_msg_id=getattr(args, "guard_reply_to", None) or args.quote,
            only_block_after_message=not bool(getattr(args, "guard_any_recent", False)),
            after_ts=getattr(args, "guard_after_ts", None),
        )

    if not args.execute:
        preview = {
            "dry_run": True,
            "backend": backend,
            "format": resolved_format,
            "title": args.title,
            "target_chat_id": target,
            "root_id": effective_root_id,
            "quote_id": effective_parent_id,
            "reply_in_thread": reply_in_thread,
            "mentions": mentions,
            "idempotency_key": args.idempotency_key,
            "char_length": len(text),
            "sha256_prefix": sha8,
            "live_chat_guard": guard_block or {"blocked": False},
            "note": "Re-run with --execute once sending is authorized.",
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    if backend == "larkx":
        if guard_block is not None:
            print(json.dumps(guard_block, ensure_ascii=False, indent=2))
            return 2
        rc, out, err = run_larkx_py(
            cfg,
            SEND_LARKX_PY,
            payload={
                "chat_id": str(args.chat_id),
                "text": text,
                "root_id": args.root,
                "quote_id": args.quote,
                "effective_root_id": effective_root_id,
                "effective_parent_id": effective_parent_id,
                "reply_in_thread": reply_in_thread,
                "mentions": mentions,
                "format": args.format,
                "title": args.title,
                "scripts_dir": scripts_dir,
                "ai_sent_ids_file": str(AI_SENT_IDS_FILE),
            },
            timeout=30,
        )
        last_line = out.strip().splitlines()[-1] if out.strip() else ""
        if last_line:
            print(last_line)
            if rc == 0:
                try:
                    parsed = json.loads(last_line)
                    if parsed.get("ok") and parsed.get("msg_id"):
                        _record_ai_sent_id(str(parsed["msg_id"]))
                except Exception:
                    pass
        if rc != 0:
            if err.strip():
                print(err.strip(), file=sys.stderr)
            return rc
        return 0

    # backend == "lark-cli"
    lark_cli = platform_compat.find_lark_cli()
    if not lark_cli:
        print("Error: lark-cli not found on PATH.", file=sys.stderr)
        return 1
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as tf:
        tf.write(text)
        tf_path = tf.name
    try:
        cmd = [
            lark_cli,
            "im",
            "+messages-send",
            "--as",
            "user",
            "--chat-id",
            args.oc_chat_id,
            "--text",
            f"@{tf_path}",
            "--json",
        ]
        if args.idempotency_key:
            cmd.extend(["--idempotency-key", args.idempotency_key[:50]])
        proc = subprocess.run(
            cmd,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            capture_output=True,
            timeout=60,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        if proc.returncode != 0:
            print((proc.stderr or proc.stdout).strip(), file=sys.stderr)
            return proc.returncode
        print(
            json.dumps(
                {
                    "ok": True,
                    "backend": "lark-cli",
                    "oc_chat_id": args.oc_chat_id,
                    "raw": proc.stdout.strip()[:500],
                },
                ensure_ascii=False,
            )
        )
        return 0
    finally:
        try:
            os.remove(tf_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="larkx_watch.py",
        description="Deterministic LarkAgentX watch/reply controller.",
    )
    p.add_argument("--larkx-dir", default=None, help="Override LarkAgentX repo directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="Check daemon, DB, .env flags, and auth status")
    sp.add_argument("--check-auth", action="store_true", help="Run live auth validation against Feishu")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("ensure-listener", help="Ensure receive-only `larkx.cli listen` is running")
    sp.add_argument("--wait-secs", type=float, default=25.0, help="Seconds to wait for WS connection (default: 25.0)")
    sp.set_defaults(fn=cmd_ensure_listener)

    sp = sub.add_parser("stop-listener", help="Stop running `larkx.cli listen` daemon(s)")
    sp.add_argument("--force", action="store_true", help="SIGKILL if process ignores SIGTERM")
    sp.set_defaults(fn=cmd_stop_listener)

    sp = sub.add_parser("resolve", help="Resolve contact/group name to numeric chat_id (and optional oc_...)")
    sp.add_argument("query", nargs="?", default="", help="Contact or group name substring")
    sp.add_argument("--remote", action="store_true", help="Also query Feishu remote search via LarkAgentX")
    sp.add_argument("--open-p2p", default=None, help="Open/resolve numeric P2P chat_id for a user_id")
    sp.add_argument("--with-oc", action="store_true", help="Also search official lark-cli for oc_... chat_id")
    sp.add_argument("--limit", type=int, default=15)
    sp.set_defaults(fn=cmd_resolve)

    sp = sub.add_parser("cursor", help="Read current messages.db watermark before sending/watching")
    sp.add_argument("--chat-id", default=None, help="Numeric chat_id")
    sp.set_defaults(fn=cmd_cursor)

    sp = sub.add_parser("watch", help="Stream or poll new messages for specific chat_id(s) or inbox mode")
    sp.add_argument("--chat-id", action="append", help="Numeric chat_id (repeatable or comma-separated)")
    sp.add_argument("--inbox", action="store_true", help="Watch all P2P private chats + group @mentions (plus any --chat-id whitelist)")
    sp.add_argument("--mention-name", action="append", help="Display name(s) to match @mentions in group chats (auto-detected if omitted)")
    sp.add_argument("--include-at-all", action="store_true", help="Also trigger on @所有人 / @All in group chats (with --inbox)")
    sp.add_argument("--ignore-chat-id", action="append", help="Numeric chat_id(s) to ignore (repeatable or comma-separated)")
    sp.add_argument("--all", action="store_true", help="Watch all chats instead of specific chat_id(s)")
    sp.add_argument("--since-id", type=int, default=None, help="Start strictly after this SQLite row id")
    sp.add_argument("--direction", choices=["in", "all"], default="in")
    sp.add_argument("--interval", type=float, default=3.0, help="Poll interval in seconds")
    sp.add_argument("--once", action="store_true", help="Print any new messages once and exit")
    sp.add_argument("--wait", type=float, default=None, help="Block up to N seconds for next message batch")
    sp.add_argument("--state-file", default=None, help="Persist/resume cursor JSON file")
    sp.add_argument("--max-chars", type=int, default=400, help="Truncate long event lines (0 = unlimited)")
    sp.add_argument("--no-listener-check", action="store_true", help="Skip checking larkx.cli listen liveness")
    sp.add_argument("--gate-config", default=None, help="Path to Feishu AI Avatar config.json to enable LLM decision gate")
    sp.add_argument("--gate-env", default=None, help="Optional path to .env file with GATE_API_KEY")
    sp.set_defaults(fn=cmd_watch)

    sp = sub.add_parser("recent", help="Read recent full messages from DB (with optional WS-gap backfill)")
    sp.add_argument("--chat-id", required=True, help="Numeric chat_id")
    sp.add_argument("--since-id", type=int, default=None)
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--sync", action="store_true", help="Pull latest history from Feishu into DB first")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_recent)

    sp = sub.add_parser("download-media", help="Download IMAGE/FILE/AUDIO/MEDIA or POST inline images via LarkAgentX")
    sp.add_argument("--msg-id", default=None, help="Numeric Feishu msg_id")
    sp.add_argument("--db-id", type=int, default=None, help="SQLite row id in messages.db")
    sp.add_argument(
        "--out-dir",
        default=str(Path(tempfile.gettempdir()) / "larkx-media") if platform_compat.IS_WINDOWS else "/tmp/larkx-media",
    )
    sp.add_argument("--prefix", default="")
    sp.set_defaults(fn=cmd_download_media)

    sp = sub.add_parser("refetch", help="Refetch real content for an unsupported-version placeholder message")
    sp.add_argument("--msg-id", default=None, help="Numeric Feishu msg_id")
    sp.add_argument("--db-id", type=int, default=None, help="SQLite row id in messages.db")
    sp.add_argument("--chat-id", default=None, help="Optional numeric chat_id")
    sp.add_argument("--no-update-db", action="store_true", help="Do not write recovered content back to messages.db")
    sp.set_defaults(fn=cmd_refetch)

    sp = sub.add_parser("sync-active", help="Incrementally backfill lagging/gapped active chats from Feishu feed")
    sp.add_argument("--feed-count", type=int, default=40, help="Number of recent feed cards to inspect (default 40)")
    sp.add_argument("--max-chats", type=int, default=6, help="Max lagging chats to pull per run (default 6)")
    sp.add_argument("--max-positions", type=int, default=20, help="Max missing positions per chat per run (default 20)")
    sp.add_argument("--max-age-secs", type=int, default=3600, help="Skip chats older than N seconds (default 3600)")
    sp.add_argument("--ignore-chat-id", action="append", default=None, help="Chat ID(s) to skip")
    sp.add_argument("--priority-chat-id", action="append", default=None, help="Priority chat ID(s) always checked")
    sp.add_argument("--no-interior-gaps", action="store_true", help="Disable recent interior position-hole detection")
    sp.add_argument("--gap-window", type=int, default=10, help="Recent positions window for interior hole detection")
    sp.add_argument("--state-file", default=None, help="JSON state file for empty/recalled slot cache")
    sp.add_argument("--dry-run", action="store_true", help="Inspect lagging chats without pulling or writing DB")
    sp.set_defaults(fn=cmd_sync_active)

    sp = sub.add_parser("send", help="Send a text or rich-text (POST) reply via LarkAgentX (or official lark-cli)")
    sp.add_argument("--chat-id", default=None, help="Numeric chat_id (for larkx backend)")
    sp.add_argument("--oc-chat-id", default=None, help="Official oc_... chat_id (for lark-cli backend)")
    sp.add_argument("--backend", choices=["auto", "larkx", "lark-cli"], default="auto")
    sp.add_argument("--format", choices=["auto", "rich", "plain"], default="auto", help="Message format for larkx (default: auto-detect Markdown -> Feishu POST RichText)")
    sp.add_argument("--title", default=None, help="Optional title for Feishu POST RichText message")
    sp.add_argument("--root", default=None, help="Topic/thread root msg_id (larkx; sets isReplyInThread=True)")
    sp.add_argument("--quote", default=None, help="Quote/reply-to msg_id (sets rootId+parentId without forcing a topic; auto-@mentions sender in groups)")
    sp.add_argument("--at", action="append", default=None, help="Mention user(s) as numeric user_id or user_id:DisplayName (repeatable)")
    sp.add_argument("--no-auto-at", action="store_true", help="Disable automatic @mention of quoted sender in group chats")
    sp.add_argument("--live-guard-secs", type=int, default=180, help="Abort send if owner manually replied in this chat within N seconds (0 to disable)")
    sp.add_argument("--guard-reply-to", default=None, help="Original msg_id being replied to (for accurate live_chat_guard when --quote is omitted in topics)")
    sp.add_argument("--guard-after-ts", type=float, default=None, help="Unix timestamp (seconds or ms) of trigger event for live_chat_guard strict-after checks")
    sp.add_argument("--guard-any-recent", action="store_true", help="Fallback live_chat_guard to block on any owner reply within --live-guard-secs (disables only_block_after_message)")
    sp.add_argument("--force-after-owner", action="store_true", help="Override pre-send live_chat_guard (ONLY use on explicit owner_ai_summon)")
    sp.add_argument("--idempotency-key", default=None, help="Idempotency key (lark-cli, max 50 chars)")
    tg = sp.add_mutually_exclusive_group(required=True)
    tg.add_argument("--text", default=None)
    tg.add_argument("--text-file", default=None)
    tg.add_argument("--text-stdin", action="store_true")
    sp.add_argument("--execute", action="store_true", help="Actually send (omit for dry-run preview)")
    sp.set_defaults(fn=cmd_send)

    return p


def main() -> int:
    platform_compat.ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()
    cfg = EnvConfig(args.larkx_dir)
    return int(args.fn(cfg, args))


if __name__ == "__main__":
    sys.exit(main())
