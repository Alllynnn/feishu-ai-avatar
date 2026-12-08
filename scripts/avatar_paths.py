#!/usr/bin/env python3
"""Shared path, config, and environment variable resolver for Feishu AI Avatar.

Zero hardcoded personal paths, usernames, IDs, or domains.
Resolution order:
1. Explicit CLI flag (when provided by caller)
2. Environment variable (`FEISHU_AVATAR_*`, `LARKX_DIR`, `GATE_*`)
3. Local `.env` file (`~/.config/feishu-ai-avatar/.env` or `<repo>/.env`)
4. Sensible XDG/HOME defaults (`~/.config/feishu-ai-avatar/...`)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_DIR_REL = Path(".config") / "feishu-ai-avatar"


def load_dotenv_file(path: Path) -> Dict[str, str]:
    """Parse a simple KEY=VALUE .env file without mutating os.environ."""
    result: Dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                result[k] = v
    except OSError:
        return result
    return result


def get_state_dir() -> Path:
    raw = os.environ.get("FEISHU_AVATAR_STATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / DEFAULT_STATE_DIR_REL


def get_env_file(explicit: Optional[Path] = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    raw = os.environ.get("FEISHU_AVATAR_ENV_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    state_env = get_state_dir() / ".env"
    if state_env.is_file():
        return state_env
    repo_env = REPO_ROOT / ".env"
    if repo_env.is_file():
        return repo_env
    return state_env


def get_env_values(explicit_env_file: Optional[Path] = None) -> Dict[str, str]:
    """Load merged env values (repo .env < state .env < explicit .env < os.environ)."""
    merged: Dict[str, str] = {}
    for candidate in (REPO_ROOT / ".env", get_state_dir() / ".env"):
        if candidate.is_file():
            merged.update(load_dotenv_file(candidate))
    if explicit_env_file is not None:
        p = Path(explicit_env_file).expanduser()
        if p.is_file():
            merged.update(load_dotenv_file(p))
    return merged


def get_config_path() -> Path:
    raw = os.environ.get("FEISHU_AVATAR_CONFIG", "").strip()
    if raw:
        return Path(raw).expanduser()
    env_vals = get_env_values()
    if env_vals.get("FEISHU_AVATAR_CONFIG"):
        return Path(env_vals["FEISHU_AVATAR_CONFIG"]).expanduser()
    state_cfg = get_state_dir() / "config.json"
    if state_cfg.is_file():
        return state_cfg
    local_cfg = REPO_ROOT / "config" / "local.json"
    if local_cfg.is_file():
        return local_cfg
    return state_cfg


def get_dispatch_log_path() -> Path:
    raw = os.environ.get("FEISHU_AVATAR_DISPATCH_LOG", "").strip()
    if raw:
        return Path(raw).expanduser()
    env_vals = get_env_values()
    if env_vals.get("FEISHU_AVATAR_DISPATCH_LOG"):
        return Path(env_vals["FEISHU_AVATAR_DISPATCH_LOG"]).expanduser()
    return get_state_dir() / "dispatch-log.jsonl"


def get_larkx_dir(explicit: Optional[str] = None) -> Path:
    if explicit and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    raw = os.environ.get("LARKX_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    env_vals = get_env_values()
    if env_vals.get("LARKX_DIR"):
        return Path(env_vals["LARKX_DIR"]).expanduser().resolve()
    return (Path.home() / "LarkAgentX").resolve()


def get_owner_name(cfg: Optional[dict] = None) -> str:
    env_name = os.environ.get("FEISHU_AVATAR_OWNER_NAME", "").strip()
    if env_name:
        return env_name
    if isinstance(cfg, dict):
        listener = cfg.get("listener") or {}
        if isinstance(listener, dict):
            on = str(listener.get("owner_name") or "").strip()
            if on:
                return on
            mnames = listener.get("mention_names") or []
            if isinstance(mnames, list) and mnames:
                first = str(mnames[0] or "").strip()
                if first:
                    return first
    env_vals = get_env_values()
    if env_vals.get("FEISHU_AVATAR_OWNER_NAME"):
        return env_vals["FEISHU_AVATAR_OWNER_NAME"]
    return "Owner"
