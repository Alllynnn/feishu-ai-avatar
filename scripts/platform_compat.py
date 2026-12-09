#!/usr/bin/env python3
"""Cross-platform compatibility layer (POSIX + Windows) using Python stdlib only.

Centralizes OS-specific primitives so all core scripts run natively on macOS,
Linux, and Windows without third-party dependencies or POSIX-only imports:
- Cross-platform file locking (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows)
- Retry-hardened atomic file replacement & UTF-8 atomic writes
- Safe permission updates (`os.chmod` no-op on Windows)
- Windowless subprocess spawning (`CREATE_NO_WINDOW` / `CREATE_NEW_PROCESS_GROUP`)
- UTF-8 subprocess environment & stdio helpers
- Cross-platform SQLite read-only URI (`Path.as_uri()`)
- Cross-platform `.venv` Python / `pythonw.exe` / `lark-cli` discovery
- Cross-platform process liveness check & termination (`ctypes` + `taskkill` on Windows)
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Sequence, Union

IS_WINDOWS: bool = sys.platform == "win32"

_DEFAULT_REPLACE_BACKOFFS = (0.03, 0.08, 0.18, 0.35, 0.60)

# Win32 constants (defined explicitly so cross-platform unit tests work on POSIX too)
_WIN32_CREATE_NO_WINDOW = 0x08000000
_WIN32_CREATE_NEW_PROCESS_GROUP = 0x00000200
_WIN32_STARTF_USESHOWWINDOW = 0x00000001
_WIN32_SW_HIDE = 0
_WIN32_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN32_STILL_ACTIVE = 259
_WIN32_ERROR_ACCESS_DENIED = 5
_WIN32_ERROR_SHARING_VIOLATION = 32
_WIN32_ERROR_LOCK_VIOLATION = 33


@contextlib.contextmanager
def file_lock(
    file_obj: Any,
    *,
    exclusive: bool = True,
    non_blocking: bool = False,
) -> Iterator[Any]:
    """Cross-platform advisory/byte-range file lock context manager.

    - POSIX: uses `fcntl.flock` (`LOCK_EX`/`LOCK_SH`, optional `LOCK_NB`).
    - Windows: uses `msvcrt.locking` (`LK_NBLCK`/`LK_LOCK`) on 1 byte at offset 0
      (safe on empty files without mutating content; unlocks via `LK_UNLCK` on exit).
    - Lock contention with `non_blocking=True` consistently raises `BlockingIOError`.
    """
    fd = file_obj.fileno()

    if IS_WINDOWS:
        import msvcrt  # type: ignore[import-not-found]

        try:
            file_obj.flush()
        except OSError:
            pass

        orig_pos: Optional[int] = None
        try:
            orig_pos = file_obj.tell()
        except OSError:
            orig_pos = None

        file_obj.seek(0)
        if non_blocking:
            mode = (
                getattr(msvcrt, "LK_NBLCK", 2)
                if exclusive
                else getattr(msvcrt, "LK_NBRLCK", getattr(msvcrt, "LK_NBLCK", 2))
            )
        else:
            mode = (
                getattr(msvcrt, "LK_LOCK", 1)
                if exclusive
                else getattr(msvcrt, "LK_RLCK", getattr(msvcrt, "LK_LOCK", 1))
            )

        try:
            msvcrt.locking(fd, mode, 1)
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            if (
                exc.errno in (errno.EACCES, errno.EDEADLK)
                or winerr in (_WIN32_ERROR_SHARING_VIOLATION, _WIN32_ERROR_LOCK_VIOLATION)
            ):
                raise BlockingIOError(errno.EAGAIN, f"File is locked: {exc}") from exc
            raise

        try:
            file_mode = str(getattr(file_obj, "mode", "") or "")
            if "a" in file_mode:
                try:
                    file_obj.seek(0, os.SEEK_END)
                except OSError:
                    pass
            elif orig_pos is not None:
                try:
                    file_obj.seek(orig_pos)
                except OSError:
                    pass
            yield file_obj
        finally:
            try:
                file_obj.flush()
            except OSError:
                pass
            try:
                file_obj.seek(0)
                msvcrt.locking(fd, getattr(msvcrt, "LK_UNLCK", 0), 1)
            except OSError:
                pass
    else:
        import fcntl  # type: ignore[import-not-found]

        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if non_blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise BlockingIOError(exc.errno, exc.strerror) from exc
            raise
        try:
            yield file_obj
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass


def safe_chmod(path: Union[Path, str], mode: int) -> None:
    """Apply POSIX file permissions; safely skipped on Windows."""
    if IS_WINDOWS:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def atomic_replace(
    src: Union[Path, str],
    dst: Union[Path, str],
    retries: int = 5,
) -> None:
    """Replace `dst` with `src`, retrying Windows transient PermissionError / sharing locks.

    On POSIX, `PermissionError` indicates a real permission issue and fails fast without retries.
    """
    max_retries = max(0, int(retries)) if IS_WINDOWS else 0
    for attempt in range(max_retries + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            is_retryable = IS_WINDOWS and (
                isinstance(exc, PermissionError)
                or winerr in (_WIN32_ERROR_ACCESS_DENIED, _WIN32_ERROR_SHARING_VIOLATION, _WIN32_ERROR_LOCK_VIOLATION)
                or exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)
            )
            if not is_retryable or attempt >= max_retries:
                raise
            delay = (
                _DEFAULT_REPLACE_BACKOFFS[attempt]
                if attempt < len(_DEFAULT_REPLACE_BACKOFFS)
                else _DEFAULT_REPLACE_BACKOFFS[-1]
            )
            time.sleep(delay)


def atomic_write_text(
    path: Union[Path, str],
    content: str,
    mode: Optional[int] = 0o600,
    retries: int = 5,
) -> None:
    """Atomically write UTF-8 text to `path` via a same-directory temp file + retry replace."""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dst.parent),
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(content)
            tf.flush()
        if mode is not None:
            safe_chmod(tmp_path, mode)
        atomic_replace(tmp_path, dst, retries=retries)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def subprocess_hidden_kwargs(*, detached: bool = False) -> Dict[str, Any]:
    """Return platform-appropriate subprocess kwargs for windowless/detached execution.

    On Windows:
    - Short commands use `CREATE_NO_WINDOW`.
    - Detached background daemons use `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`
      (NEVER combines `DETACHED_PROCESS` and `CREATE_NO_WINDOW`, which Win32 forbids).
    - Also attaches `STARTUPINFO` with `STARTF_USESHOWWINDOW` + `SW_HIDE` whenever
      `subprocess.STARTUPINFO` is available for double protection against console flashes.
    On POSIX:
    - Short commands return `{}`; detached processes return `{"start_new_session": True}`.
    """
    if IS_WINDOWS:
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW)
        new_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _WIN32_CREATE_NEW_PROCESS_GROUP)
        flags = (no_win | new_grp) if detached else no_win
        kwargs: Dict[str, Any] = {"creationflags": flags}
        startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
        if startupinfo_cls is not None:
            si = startupinfo_cls()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", _WIN32_STARTF_USESHOWWINDOW)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", _WIN32_SW_HIDE)
            kwargs["startupinfo"] = si
        return kwargs
    if detached:
        return {"start_new_session": True}
    return {}


def is_windows_admin() -> bool:
    """Return True when the current process is running elevated (Administrator) on Windows."""
    if not IS_WINDOWS:
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:
        return False


def utf8_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a copy of the environment with UTF-8 enforced for Python child processes."""
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def ensure_utf8_stdio() -> None:
    """Best-effort UTF-8 reconfiguration for stdout/stderr on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                enc = str(getattr(stream, "encoding", "") or "").lower().replace("-", "")
                if enc and enc != "utf8":
                    stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def sqlite_ro_uri(db_path: Union[Path, str]) -> str:
    """Build a standards-compliant SQLite read-only URI safe for Windows drive letters & spaces."""
    return f"{Path(db_path).expanduser().resolve().as_uri()}?mode=ro"


def register_shutdown_signals(handler: Callable[[int, Any], Any]) -> None:
    """Register graceful shutdown signal handlers across POSIX and Windows."""
    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, RuntimeError):
            pass


def find_existing_venv_python(larkx_dir: Union[Path, str]) -> Optional[Path]:
    """Return the venv Python path inside `larkx_dir` if present (safe for POSIX symlinks), else None."""
    base = Path(larkx_dir).expanduser()
    if IS_WINDOWS:
        candidates = (
            base / ".venv" / "Scripts" / "python.exe",
            base / "venv" / "Scripts" / "python.exe",
            base / ".venv" / "Scripts" / "python",
            base / "venv" / "Scripts" / "python",
        )
    else:
        candidates = (
            base / ".venv" / "bin" / "python",
            base / "venv" / "bin" / "python",
            base / ".venv" / "bin" / "python3",
            base / "venv" / "bin" / "python3",
        )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def find_venv_python(larkx_dir: Union[Path, str]) -> Path:
    """Locate the Python interpreter inside a LarkAgentX virtual environment, falling back to sys.executable."""
    return find_existing_venv_python(larkx_dir) or Path(sys.executable)


def find_pythonw(python_exe: Optional[Union[Path, str]] = None) -> Path:
    """Locate sibling `pythonw.exe` on Windows for windowless daemon execution; fallback to `python.exe`."""
    exe = Path(python_exe) if python_exe is not None else Path(sys.executable)
    if IS_WINDOWS:
        cand = exe.with_name("pythonw.exe")
        if cand.is_file():
            return cand
    return exe


def find_lark_cli(extra_candidates: Sequence[Union[str, Path]] = ()) -> Optional[str]:
    """Locate the official `lark-cli` executable across PATH and common platform install directories."""
    if IS_WINDOWS:
        for name in ("lark-cli.exe", "lark-cli.cmd", "lark-cli.bat", "lark-cli"):
            found = shutil.which(name)
            if found:
                return found

        candidates: list[Path] = [Path(c).expanduser() for c in extra_candidates if str(c).strip()]
        appdata = os.environ.get("APPDATA", "").strip()
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        userprofile = os.environ.get("USERPROFILE", "").strip()
        home = Path(userprofile) if userprofile else Path.home()

        if appdata:
            candidates.extend(
                [
                    Path(appdata) / "npm" / "lark-cli.cmd",
                    Path(appdata) / "npm" / "lark-cli.exe",
                ]
            )
        if localappdata:
            candidates.extend(
                [
                    Path(localappdata) / "Programs" / "lark-cli" / "lark-cli.exe",
                    Path(localappdata) / "Programs" / "lark-cli.exe",
                ]
            )
        candidates.extend(
            [
                home / ".local" / "bin" / "lark-cli.exe",
                home / ".local" / "bin" / "lark-cli.cmd",
                home / "scoop" / "shims" / "lark-cli.exe",
                home / "scoop" / "shims" / "lark-cli.cmd",
            ]
        )
        for cand in candidates:
            if cand.is_file():
                return str(cand)
        return None

    found = shutil.which("lark-cli")
    if found:
        return found
    candidates = [Path(c).expanduser() for c in extra_candidates if str(c).strip()]
    candidates.extend(
        [
            Path("/opt/homebrew/bin/lark-cli"),
            Path("/usr/local/bin/lark-cli"),
            Path.home() / ".local" / "bin" / "lark-cli",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def is_pid_alive(pid: int) -> bool:
    """Return True if process `pid` is currently alive."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if IS_WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            err = kernel32.GetLastError()
            return err == _WIN32_ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == _WIN32_STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_pid(pid: int, *, force: bool = False, timeout: float = 3.0) -> bool:
    """Terminate process `pid` gracefully or forcefully. Returns True if process exited."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return True
    if pid_int <= 0:
        return True

    if IS_WINDOWS:
        cmd = ["taskkill", "/PID", str(pid_int), "/T"]
        if force:
            cmd.append("/F")
        try:
            subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=utf8_env(),
                timeout=max(5.0, float(timeout) + 2.0),
                **subprocess_hidden_kwargs(),
            )
        except Exception:
            pass
    else:
        sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
        try:
            os.kill(pid_int, sig)
        except ProcessLookupError:
            return True
        except OSError:
            pass

    deadline = time.time() + max(0.0, float(timeout))
    while time.time() < deadline:
        if not is_pid_alive(pid_int):
            return True
        time.sleep(0.1)
    return not is_pid_alive(pid_int)
