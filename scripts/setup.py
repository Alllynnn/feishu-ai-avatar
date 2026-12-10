#!/usr/bin/env python3
"""Interactive initialization wizard and environment doctor for Feishu AI Avatar.

Generates parameterized local configuration under `~/.config/feishu-ai-avatar/`
(never modifies tracked files in the repository):
- `config.json`      : Multi-lane inbox, decision gate, live_chat_guard, bot identity
- `.env`             : Local paths & optional LLM gatekeeper API key (chmod 600)
- `webhook.json`     : Webhook endpoint + HMAC-SHA256 secret (chmod 600)
- LaunchAgent plist  : Optional macOS background service under `~/Library/LaunchAgents/`
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import avatar_paths  # noqa: E402
import platform_compat  # noqa: E402


def _prompt(label: str, default: str = "", secret: bool = False) -> str:
    suffix = f" [{default}]" if default and not secret else (" [***]" if default and secret else "")
    prompt_str = f"{label}{suffix}: "
    try:
        if secret:
            import getpass

            val = getpass.getpass(prompt_str)
        else:
            val = input(prompt_str)
    except EOFError:
        return default
    val = val.strip()
    return val if val else default


def _prompt_bool(label: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    ans = _prompt(f"{label} ({hint})", "y" if default else "n").lower()
    if ans in ("y", "yes", "1", "true"):
        return True
    if ans in ("n", "no", "0", "false"):
        return False
    return default


def _write_secure(path: Path, content: str, mode: int = 0o600) -> None:
    platform_compat.atomic_write_text(path, content, mode=mode)


_MAX_INSPECT_BYTES = 512 * 1024
_AUTOMATION_KEYWORD_RE = re.compile(r"(lark|feishu|飞书)", re.IGNORECASE)
_AUTOMATION_ALLOWED_KEYS = frozenset({"name", "status", "prompt", "command", "enabled"})
_AUTOMATION_SECRET_KEY_TOKENS = ("secret", "token", "key", "password", "cookie", "auth")
_AUTOMATION_PAUSED_VALUES = frozenset({"paused", "disabled", "inactive"})
_AUTOMATION_ACTIVE_VALUES = frozenset({"active", "enabled", "running"})


def _strip_toml_scalar(raw_val: str) -> str:
    """Extract a simple TOML scalar string/bool value without evaluating expressions."""
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ('"', "'"):
        q = val[0]
        if len(val) >= 6 and val[:3] == q * 3:
            end = val.find(q * 3, 3)
            return val[3:end] if end != -1 else val[3:]
        end = val.find(q, 1)
        return val[1:end] if end != -1 else val[1:]
    # Unquoted scalar: strip inline comment
    if "#" in val:
        val = val.split("#", 1)[0]
    return val.strip()


def _unclosed_multiline_delim(raw_val: str) -> Optional[str]:
    """Return triple-quote delimiter if `raw_val` opens a multi-line TOML string not closed on the same line."""
    v = raw_val.lstrip()
    for delim in ('"""', "'''"):
        if v.startswith(delim):
            rest = v[3:]
            if delim not in rest:
                return delim
            return None
    return None


def _read_text_bounded(path: Path, max_bytes: int = _MAX_INSPECT_BYTES) -> str:
    try:
        if not path.is_file():
            return ""
        with open(path, "rb") as f:
            raw = f.read(max_bytes)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _locate_larkx_package_dir(larkx_dir: Union[Path, str]) -> Optional[Path]:
    """Locate the read-only `larkx` package directory without importing or executing code."""
    base = Path(larkx_dir).expanduser()
    if not base.exists():
        return None
    direct_candidates = [
        base / "larkx",
        base / "src" / "larkx",
        base / ".venv" / "Lib" / "site-packages" / "larkx",
        base / "venv" / "Lib" / "site-packages" / "larkx",
    ]
    for cand in direct_candidates:
        if cand.is_dir():
            return cand
    for venv_name in (".venv", "venv"):
        lib_dir = base / venv_name / "lib"
        if lib_dir.is_dir():
            for py_dir in sorted(lib_dir.glob("python*")):
                cand = py_dir / "site-packages" / "larkx"
                if cand.is_dir():
                    return cand
    return None


def detect_larkx_capabilities(larkx_dir: Union[Path, str]) -> Dict[str, Any]:
    """Read-only inspection of a local LarkAgentX checkout/venv to distinguish upstream vs enhanced builds.

    Never imports or executes any code from `larkx_dir`.
    """
    pkg_dir = _locate_larkx_package_dir(larkx_dir)
    if pkg_dir is None:
        return {
            "found": False,
            "package_dir": "",
            "tier": "unknown",
            "listener_health": False,
            "incremental_backfill": False,
            "reaction_watch_fallback": False,
            "refetch_by_ids": False,
        }

    client_txt = _read_text_bounded(pkg_dir / "client.py")
    storage_txt = _read_text_bounded(pkg_dir / "storage.py")
    health_sources = [
        _read_text_bounded(pkg_dir / name)
        for name in ("cli.py", "ws.py", "listener.py", "health.py")
    ]
    health_blob = "\n".join(health_sources)

    has_listener_health = "listener_health" in health_blob
    has_incremental_backfill = bool(
        re.search(r"\bdef\s+pull_active_feed\b", client_txt)
        and re.search(r"\bdef\s+get_chats_info\b", client_txt)
    )
    has_reaction_fallback = bool(
        re.search(r"\bdef\s+pull_reactions\b", client_txt)
        and re.search(r"\bdef\s+save_reaction\b", storage_txt)
    )
    has_refetch_by_ids = bool(re.search(r"\bdef\s+pull_messages_by_ids\b", client_txt))

    is_enhanced = any((has_listener_health, has_incremental_backfill, has_reaction_fallback))
    return {
        "found": True,
        "package_dir": str(pkg_dir),
        "tier": "enhanced" if is_enhanced else "standard",
        "listener_health": has_listener_health,
        "incremental_backfill": has_incremental_backfill,
        "reaction_watch_fallback": has_reaction_fallback,
        "refetch_by_ids": has_refetch_by_ids,
    }


def detect_conflicting_automations(home_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Scan `~/.codex/automations` strictly for `automation.toml` files without reading secrets.

    - Only opens files named `automation.toml` (ignores sibling `.toml` files such as `secrets.toml`).
    - Streams the entire file line-by-line (no 32 KiB truncation) so trailing `status = "PAUSED"`
      is always parsed accurately.
    - Skips any key whose name suggests credentials (`secret`, `token`, `key`, `password`, `cookie`, `auth`),
      inspecting only `name`, `status`, `prompt`, `command`, and `enabled`.
    - Returns a list of dicts: `{"path": Path, "name": str, "status": "active" | "unknown"}`.
      Entries explicitly marked `PAUSED` / `DISABLED` / `INACTIVE` or `enabled = false` are excluded.
    """
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    auto_root = home / ".codex" / "automations"
    if not auto_root.is_dir():
        return []

    candidates: List[Dict[str, Any]] = []
    seen: set[Path] = set()
    for pat in ("automation.toml", "*/automation.toml"):
        for path in sorted(auto_root.glob(pat)):
            if not path.is_file() or path in seen:
                continue
            seen.add(path)
            parent_match = bool(
                path.parent != auto_root and _AUTOMATION_KEYWORD_RE.search(path.parent.name)
            )
            keyword_matched = parent_match
            parsed_name = ""
            status_state = "unknown"
            multiline_delim: Optional[str] = None
            multiline_key: Optional[str] = None

            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for raw_line in f:
                        if multiline_delim is not None:
                            closing_idx = raw_line.find(multiline_delim)
                            chunk = raw_line[:closing_idx] if closing_idx != -1 else raw_line
                            if multiline_key in ("name", "prompt", "command") and _AUTOMATION_KEYWORD_RE.search(chunk):
                                keyword_matched = True
                            if closing_idx != -1:
                                multiline_delim = None
                                multiline_key = None
                            continue

                        stripped = raw_line.strip()
                        if not stripped or stripped.startswith("#") or stripped.startswith("["):
                            continue
                        if "=" not in stripped:
                            continue
                        raw_key, raw_val = stripped.split("=", 1)
                        key = raw_key.strip().strip('"').strip("'").lower()
                        unclosed = _unclosed_multiline_delim(raw_val)

                        # Never inspect values of keys that may contain credentials
                        if any(tok in key for tok in _AUTOMATION_SECRET_KEY_TOKENS):
                            if unclosed is not None:
                                multiline_delim = unclosed
                                multiline_key = None
                            continue

                        if key not in _AUTOMATION_ALLOWED_KEYS:
                            if unclosed is not None:
                                multiline_delim = unclosed
                                multiline_key = None
                            continue

                        if unclosed is not None:
                            multiline_delim = unclosed
                            multiline_key = key
                            first_chunk = raw_val.lstrip()[3:]
                            if key in ("name", "prompt", "command") and _AUTOMATION_KEYWORD_RE.search(first_chunk):
                                keyword_matched = True
                            continue

                        scalar = _strip_toml_scalar(raw_val)
                        if key == "status":
                            low_st = scalar.lower()
                            if low_st in _AUTOMATION_PAUSED_VALUES:
                                status_state = "paused"
                            elif low_st in _AUTOMATION_ACTIVE_VALUES:
                                status_state = "active"
                        elif key == "enabled":
                            low_en = scalar.lower()
                            if low_en == "false":
                                status_state = "paused"
                            elif low_en == "true" and status_state != "paused":
                                status_state = "active"
                        elif key == "name":
                            if scalar:
                                parsed_name = scalar
                            if _AUTOMATION_KEYWORD_RE.search(scalar):
                                keyword_matched = True
                        elif key in ("prompt", "command"):
                            if _AUTOMATION_KEYWORD_RE.search(scalar):
                                keyword_matched = True
            except OSError:
                continue

            if status_state == "paused":
                continue
            if keyword_matched:
                candidates.append(
                    {
                        "path": path,
                        "name": parsed_name or path.parent.name,
                        "status": status_state,
                    }
                )
    return candidates


def render_launchagent_plist(
    *,
    label: str,
    python_bin: str,
    repo_dir: Path,
    user_home: Path,
    config_path: Path,
    state_dir: Path,
    larkx_dir: Path,
    log_path: Path,
) -> str:
    template_path = REPO_ROOT / "deploy" / "com.feishu-ai-avatar.daemon.plist.template"
    raw = template_path.read_text(encoding="utf-8")
    replacements = {
        "__LAUNCHD_LABEL__": label,
        "__PYTHON_BIN__": python_bin,
        "__REPO_DIR__": str(repo_dir.resolve()),
        "__USER_HOME__": str(user_home.resolve()),
        "__CONFIG_PATH__": str(config_path.resolve()),
        "__STATE_DIR__": str(state_dir.resolve()),
        "__LARKX_DIR__": str(larkx_dir.resolve()),
        "__LOG_PATH__": str(log_path),
    }
    for k, v in replacements.items():
        raw = raw.replace(k, v)
    return raw


def run_doctor(state_dir: Path, config_path: Path, env_path: Path) -> int:
    print("=== Feishu AI Avatar Doctor ===\n")
    ok_all = True

    def check(name: str, passed: bool, detail: str, warn_only: bool = False) -> None:
        nonlocal ok_all
        tag = "OK  " if passed else ("WARN" if warn_only else "FAIL")
        if not passed and not warn_only:
            ok_all = False
        print(f"[{tag}] {name}: {detail}")

    py_cmd = "python" if platform_compat.IS_WINDOWS else "python3"
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    check("Python >= 3.10", sys.version_info >= (3, 10), f"{py_ver} ({sys.executable})")

    if platform_compat.IS_WINDOWS:
        pythonw = platform_compat.find_pythonw(sys.executable)
        has_pythonw = pythonw.name.lower() == "pythonw.exe" and pythonw.is_file()
        check(
            "Windows pythonw.exe (windowless background daemon)",
            has_pythonw,
            str(pythonw) if has_pythonw else f"Not found next to {sys.executable} (will fall back to python.exe)",
            warn_only=True,
        )
        is_admin = platform_compat.is_windows_admin()
        check(
            "Windows privilege level (standard user recommended)",
            not is_admin,
            "Standard user (recommended)"
            if not is_admin
            else "Running as Administrator — switch to a standard (non-admin) PowerShell window to avoid elevated orphan listener processes that standard CIM cannot inspect or stop",
            warn_only=True,
        )

    cfg_exists = config_path.is_file()
    cfg_data: Dict[str, Any] = {}
    if cfg_exists:
        try:
            cfg_data = json.loads(config_path.read_text(encoding="utf-8"))
            check("Config JSON", True, str(config_path))
        except Exception as e:
            check("Config JSON", False, f"Invalid JSON at {config_path}: {e}")
    else:
        check("Config JSON", False, f"Missing {config_path} — run `{py_cmd} scripts/setup.py`")

    env_exists = env_path.is_file()
    env_vals = avatar_paths.load_dotenv_file(env_path) if env_exists else {}
    check(".env file", env_exists, str(env_path) if env_exists else f"Not found at {env_path}", warn_only=True)

    larkx_dir = avatar_paths.get_larkx_dir(env_vals.get("LARKX_DIR"))
    larkx_venv = platform_compat.find_existing_venv_python(larkx_dir)
    has_larkx_venv = larkx_venv is not None
    check(
        "LarkAgentX checkout",
        has_larkx_venv,
        f"{larkx_dir} ({larkx_venv})" if has_larkx_venv else f"Not found at {larkx_dir} (set LARKX_DIR)",
        warn_only=True,
    )
    lx_caps = detect_larkx_capabilities(larkx_dir)
    if lx_caps["found"]:
        tier_label = (
            "enhanced (custom extensions detected)"
            if lx_caps["tier"] == "enhanced"
            else "standard upstream (e.g. larkx 2.1.0)"
        )
        cap_flags = [
            f"health={'yes' if lx_caps['listener_health'] else 'no'}",
            f"backfill={'yes' if lx_caps['incremental_backfill'] else 'no'}",
            f"reaction_poll={'yes' if lx_caps['reaction_watch_fallback'] else 'no'}",
        ]
        check(
            "LarkAgentX capability tier",
            True,
            f"{tier_label} [{', '.join(cap_flags)}] ({lx_caps['package_dir']})",
            warn_only=True,
        )
        bf_enabled = bool(((cfg_data.get("listener") or {}).get("incremental_backfill") or {}).get("enabled", False))
        rf_enabled = bool(((cfg_data.get("reaction_watch") or {}).get("fallback_poll") or {}).get("enabled", False))
        mismatch_items: List[str] = []
        if bf_enabled and not lx_caps["incremental_backfill"]:
            mismatch_items.append("listener.incremental_backfill.enabled=true")
        if rf_enabled and not lx_caps["reaction_watch_fallback"]:
            mismatch_items.append("reaction_watch.fallback_poll.enabled=true")
        if mismatch_items:
            check(
                "LarkAgentX config compatibility",
                False,
                f"Enabled features require enhanced larkx: {', '.join(mismatch_items)} — set to false for standard upstream larkx",
                warn_only=True,
            )
    else:
        check(
            "LarkAgentX capability tier",
            False,
            f"Unable to locate larkx package under {larkx_dir}",
            warn_only=True,
        )
    larkx_env_file = larkx_dir / ".env"
    if larkx_env_file.is_file():
        lx_env = avatar_paths.load_dotenv_file(larkx_env_file)
        safe_backend = lx_env.get("LARKX_AGENT_BACKEND", "").lower() == "none"
        safe_mark_read = lx_env.get("LARKX_MARK_READ", "").lower() == "false"
        check(
            "LarkAgentX receive-only safety",
            safe_backend and safe_mark_read,
            "LARKX_AGENT_BACKEND=none & LARKX_MARK_READ=false"
            if (safe_backend and safe_mark_read)
            else f"Expected LARKX_AGENT_BACKEND=none and LARKX_MARK_READ=false in {larkx_env_file}",
            warn_only=True,
        )

    wh_raw = ((cfg_data.get("listener") or {}).get("webhook_config_file")) or str(state_dir / "webhook.json")
    wh_path = Path(str(wh_raw)).expanduser()
    check("Webhook config", wh_path.is_file(), str(wh_path) if wh_path.is_file() else f"Missing {wh_path}", warn_only=True)

    lark_cli = platform_compat.find_lark_cli()
    check("Official lark-cli (optional bot/API engine)", bool(lark_cli), lark_cli or "Not in PATH (optional)", warn_only=True)

    ffmpeg = shutil.which("ffmpeg")
    check("ffmpeg (optional multimodal audio/video gate)", bool(ffmpeg), ffmpeg or "Not in PATH (optional)", warn_only=True)

    try:
        import PIL  # noqa: F401

        pil_ok = True
    except Exception:
        pil_ok = False
    check("Pillow (optional multimodal image gate)", pil_ok, "Installed" if pil_ok else "Not installed (optional)", warn_only=True)

    gate_key = os.environ.get("GATE_API_KEY") or env_vals.get("GATE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    check(
        "Layer-2 LLM Gate API Key",
        bool(gate_key),
        "Configured" if gate_key else "Not set (will run Layer-1 deterministic rules + fail-open)",
        warn_only=True,
    )

    legacy_automations = detect_conflicting_automations()
    if legacy_automations:
        formatted = []
        for entry in legacy_automations[:5]:
            p = entry["path"] if isinstance(entry, dict) else entry
            st = entry.get("status", "unknown") if isinstance(entry, dict) else "unknown"
            label = f"{p.parent.name}/{p.name}" if p.parent.name != "automations" else p.name
            formatted.append(f"{label}(status={st})")
        sample_names = ", ".join(formatted)
        check(
            "Conflicting legacy polling automations",
            False,
            f"Found {len(legacy_automations)} candidate(s) under ~/.codex/automations ({sample_names}) — disable/pause old scheduled Feishu polling before enabling the real-time daemon to avoid duplicate replies",
            warn_only=True,
        )
    else:
        check(
            "Conflicting legacy polling automations",
            True,
            "None detected under ~/.codex/automations",
            warn_only=True,
        )

    print("")
    if ok_all:
        print("Doctor summary: Core setup looks healthy.")
        return 0
    print(f"Doctor summary: Fix FAIL items above and re-run `{py_cmd} scripts/setup.py --doctor`.")
    return 1


def main() -> int:
    platform_compat.ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Interactive setup wizard & doctor for Feishu AI Avatar")
    parser.add_argument("--state-dir", default=str(avatar_paths.get_state_dir()), help="Target state/config directory")
    parser.add_argument("--non-interactive", action="store_true", help="Use defaults/flags without interactive prompts")
    parser.add_argument("--owner-name", default="", help="Your Feishu display name for @mention detection")
    parser.add_argument("--bot-name", default="AvatarBot", help="Optional Feishu bot display name")
    parser.add_argument("--larkx-dir", default="", help="Path to local LarkAgentX checkout")
    parser.add_argument("--webhook-url", default="http://127.0.0.1:8787/webhook/feishu-inbox", help="Agent webhook URL")
    parser.add_argument("--gate-base-url", default="https://api.openai.com/v1", help="Layer-2 LLM gate base URL")
    parser.add_argument("--gate-model", default="gpt-4o-mini", help="Layer-2 LLM gate model")
    parser.add_argument("--install-launchagent", action="store_true", help="Render macOS LaunchAgent plist")
    parser.add_argument("--force", action="store_true", help="Overwrite existing config.json / webhook.json / .env")
    parser.add_argument("--doctor", action="store_true", help="Run environment diagnostics only")
    args = parser.parse_args()

    state_dir = Path(args.state_dir).expanduser()
    config_path = state_dir / "config.json"
    env_path = state_dir / ".env"
    webhook_path = state_dir / "webhook.json"

    if args.doctor:
        return run_doctor(state_dir, config_path, env_path)

    print("=== Feishu AI Avatar Setup Wizard ===")
    print(f"State directory: {state_dir}\n")

    default_owner = args.owner_name or os.environ.get("FEISHU_AVATAR_OWNER_NAME") or "YourName"
    default_larkx = args.larkx_dir or str(avatar_paths.get_larkx_dir())
    default_bot = args.bot_name or "AvatarBot"

    if args.non_interactive:
        owner_name = default_owner
        mention_names = [owner_name]
        bot_name = default_bot
        larkx_dir = Path(default_larkx).expanduser()
        webhook_url = args.webhook_url
        webhook_secret = secrets.token_hex(24)
        gate_base_url = args.gate_base_url
        gate_model = args.gate_model
        gate_api_key = ""
        install_la = args.install_launchagent and (not platform_compat.IS_WINDOWS) and platform.system() == "Darwin"
    else:
        owner_name = _prompt("1. Your Feishu display name (for group @mention matching)", default_owner)
        extra_mentions = _prompt("   Additional @mention aliases (comma-separated, optional)", "")
        mention_names: List[str] = [owner_name]
        for x in extra_mentions.split(","):
            s = x.strip()
            if s and s not in mention_names:
                mention_names.append(s)

        bot_name = _prompt("2. Feishu Bot display name (optional, for dual-identity replies)", default_bot)
        larkx_dir = Path(_prompt("3. Local LarkAgentX directory", default_larkx)).expanduser()
        webhook_url = _prompt(
            "4. Agent wakeup Webhook URL (T3 Code / local bridge / custom HTTP)",
            args.webhook_url,
        )
        webhook_secret = _prompt("   Webhook HMAC-SHA256 secret (Enter to auto-generate)", "") or secrets.token_hex(24)
        gate_base_url = _prompt("5. Optional Layer-2 LLM Gate Base URL", args.gate_base_url)
        gate_model = _prompt("   Optional Layer-2 LLM Gate Model", args.gate_model)
        gate_api_key = _prompt("   Optional Layer-2 LLM Gate API Key (leave empty to skip)", "", secret=True)
        install_la = (
            _prompt_bool("6. Generate macOS LaunchAgent plist for background daemon?", default=False)
            if (not platform_compat.IS_WINDOWS and platform.system() == "Darwin")
            else False
        )

    state_dir.mkdir(parents=True, exist_ok=True)

    # 1. Generate config.json
    if config_path.is_file() and not args.force:
        print(f"[SKIP] {config_path} already exists (pass --force to overwrite).")
    else:
        example_path = REPO_ROOT / "config" / "feishu-inbox-config.example.json"
        cfg = json.loads(example_path.read_text(encoding="utf-8"))
        log_path = (
            Path.home() / "Library" / "Logs" / "feishu-ai-avatar-daemon.log"
            if (not platform_compat.IS_WINDOWS and platform.system() == "Darwin")
            else state_dir / "daemon.log"
        )
        cfg["listener"]["owner_name"] = owner_name
        cfg["listener"]["mention_names"] = mention_names
        cfg["listener"]["webhook_config_file"] = str(webhook_path)
        cfg["listener"]["state_file"] = str(state_dir / "cursor.json")
        cfg["listener"]["push_state_file"] = str(state_dir / "lane-push-state.json")
        cfg["listener"]["log_file"] = str(log_path)
        lx_caps = detect_larkx_capabilities(larkx_dir)
        cfg["listener"]["incremental_backfill"]["enabled"] = bool(lx_caps["incremental_backfill"])
        cfg["reaction_watch"]["fallback_poll"]["enabled"] = bool(lx_caps["reaction_watch_fallback"])
        cfg["decision_gate"]["base_url"] = gate_base_url
        cfg["decision_gate"]["model"] = gate_model
        cfg["decision_gate"]["env_file"] = str(env_path)
        cfg["decision_gate"]["log_file"] = str(state_dir / "gate-decisions.log")
        cfg["owner_bot_dm"]["bot_name"] = bot_name
        cfg["bot_identity"]["bot_name"] = bot_name
        cfg["bot_identity"]["mention_names"] = [bot_name]
        cfg["auto_shard_pool"]["auto_bindings_file"] = str(state_dir / "auto-bindings.json")
        cfg["pmo_collaboration"]["dispatch_log_file"] = str(state_dir / "dispatch-log.jsonl")
        config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            f"[OK]   Wrote {config_path} "
            f"(larkx tier={lx_caps['tier']}, incremental_backfill={lx_caps['incremental_backfill']}, "
            f"reaction_fallback_poll={lx_caps['reaction_watch_fallback']})"
        )

    # 2. Generate .env (chmod 600)
    if env_path.is_file() and not args.force:
        print(f"[SKIP] {env_path} already exists (pass --force to overwrite).")
    else:
        env_lines = [
            f"LARKX_DIR={larkx_dir}",
            f"FEISHU_AVATAR_CONFIG={config_path}",
            f"FEISHU_AVATAR_STATE_DIR={state_dir}",
            f"FEISHU_AVATAR_DISPATCH_LOG={state_dir / 'dispatch-log.jsonl'}",
            f"FEISHU_AVATAR_OWNER_NAME={owner_name}",
            f"GATE_BASE_URL={gate_base_url}",
            f"GATE_MODEL={gate_model}",
            f"GATE_API_KEY={gate_api_key}",
        ]
        _write_secure(env_path, "\n".join(env_lines) + "\n", mode=0o600)
        print(f"[OK]   Wrote {env_path} (mode 600)")

    # 3. Generate webhook.json (chmod 600)
    if webhook_path.is_file() and not args.force:
        print(f"[SKIP] {webhook_path} already exists (pass --force to overwrite).")
    else:
        wh_obj = {
            "webhook_url": webhook_url,
            "secret": webhook_secret,
            "header_signature_name": "X-Webhook-Signature",
        }
        _write_secure(webhook_path, json.dumps(wh_obj, ensure_ascii=False, indent=2) + "\n", mode=0o600)
        print(f"[OK]   Wrote {webhook_path} (mode 600)")

    # 4. Optional macOS LaunchAgent plist / Windows Task Scheduler guidance
    if platform_compat.IS_WINDOWS:
        if args.install_launchagent:
            print("[SKIP] macOS LaunchAgent plist is not applicable on Windows.")
        print(
            "[INFO] Windows background daemon: register a windowless Task Scheduler job with:\n"
            "       powershell -ExecutionPolicy Bypass -File deploy/register-windows-task.ps1 -Install\n"
            "       (or: powershell -ExecutionPolicy Bypass -File scripts/install.ps1 -RegisterTask)"
        )
    elif install_la:
        label = "com.feishu-ai-avatar.daemon"
        plist_dest = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        log_dest = Path.home() / "Library" / "Logs" / "feishu-ai-avatar-daemon.log"
        plist_content = render_launchagent_plist(
            label=label,
            python_bin=sys.executable,
            repo_dir=REPO_ROOT,
            user_home=Path.home(),
            config_path=config_path,
            state_dir=state_dir,
            larkx_dir=larkx_dir,
            log_path=log_dest,
        )
        plist_dest.parent.mkdir(parents=True, exist_ok=True)
        plist_dest.write_text(plist_content, encoding="utf-8")
        print(f"[OK]   Wrote LaunchAgent plist: {plist_dest}")
        print(f"       Load it with: launchctl bootstrap gui/$(id -u) {plist_dest}")

    py_cmd = "python" if platform_compat.IS_WINDOWS else "python3"
    print("\nNext steps:")
    print(f"  1. Review {config_path} (add project_routes / bot_identity / force_topic_chat_ids).")
    print("  2. Copy templates/AGENTS.template.md into your agent workspace as AGENTS.md.")
    print(f"  3. Run `{py_cmd} scripts/setup.py --doctor` to verify everything is green.")
    if platform_compat.IS_WINDOWS:
        print(f"  4. Start in foreground: `{py_cmd} scripts/feishu_inbox_daemon.py`")
        print("     Or register windowless auto-start task: `powershell -ExecutionPolicy Bypass -File deploy/register-windows-task.ps1 -Install`")
    else:
        print(f"  4. Start the daemon: `{py_cmd} scripts/feishu_inbox_daemon.py` (or load the macOS LaunchAgent).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
