#!/usr/bin/env python3
"""Cross-platform and Windows compatibility unit tests.

Runs natively on macOS, Linux, and Windows (including GitHub Actions `windows-latest`),
covering both real OS primitives and mocked Windows-specific code paths so regressions
are caught on every platform.
"""

from __future__ import annotations

import argparse
import errno
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import feishu_inbox_daemon  # noqa: E402
import larkx_watch  # noqa: E402
import platform_compat  # noqa: E402
import setup as setup_mod  # noqa: E402


class TestWindowsCompat(unittest.TestCase):
    def test_file_lock_mutual_exclusion_and_non_blocking_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "daemon.lock"
            # Open two independent file handles to the same empty file
            with open(lock_path, "a+", encoding="utf-8") as f1, open(lock_path, "a+", encoding="utf-8") as f2:
                with platform_compat.file_lock(f1, exclusive=True, non_blocking=True):
                    with self.assertRaises(BlockingIOError):
                        with platform_compat.file_lock(f2, exclusive=True, non_blocking=True):
                            pass
                # Once released by f1, f2 acquires cleanly
                with platform_compat.file_lock(f2, exclusive=True, non_blocking=True):
                    f2.write("ok\n")
                    f2.flush()

    def test_file_lock_windows_msvcrt_contract_and_conflict(self) -> None:
        calls: list[tuple[int, int, int]] = []
        locked_fds: set[int] = set()

        fake_msvcrt = types.SimpleNamespace(
            LK_UNLCK=0,
            LK_LOCK=1,
            LK_NBLCK=2,
            LK_RLCK=3,
            LK_NBRLCK=4,
        )

        def fake_locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append((fd, mode, nbytes))
            if mode == fake_msvcrt.LK_UNLCK:
                locked_fds.discard(fd)
                return
            if locked_fds:
                raise PermissionError(errno.EACCES, "Permission denied")
            locked_fds.add(fd)

        fake_msvcrt.locking = fake_locking

        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "win.lock"
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt}),
                open(lock_path, "a+", encoding="utf-8") as f1,
                open(lock_path, "a+", encoding="utf-8") as f2,
            ):
                with platform_compat.file_lock(f1, exclusive=True, non_blocking=True):
                    self.assertEqual(calls[0][1], fake_msvcrt.LK_NBLCK)
                    self.assertEqual(calls[0][2], 1)
                    with self.assertRaises(BlockingIOError):
                        with platform_compat.file_lock(f2, exclusive=True, non_blocking=True):
                            pass
                # Exit must unlock 1 byte via LK_UNLCK
                self.assertEqual(calls[-1][1], fake_msvcrt.LK_UNLCK)
                self.assertEqual(calls[-1][2], 1)

    def test_file_lock_non_contention_oserror_propagates(self) -> None:
        # Windows branch: EBADF must NOT be swallowed/converted into BlockingIOError
        fake_msvcrt = types.SimpleNamespace(
            LK_UNLCK=0,
            LK_LOCK=1,
            LK_NBLCK=2,
            LK_RLCK=3,
            LK_NBRLCK=4,
            locking=mock.Mock(side_effect=OSError(errno.EBADF, "Bad file descriptor")),
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ebadf.lock"
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt}),
                open(p, "a+", encoding="utf-8") as fh,
            ):
                with self.assertRaises(OSError) as ctx:
                    with platform_compat.file_lock(fh, exclusive=True, non_blocking=True):
                        pass
                self.assertNotIsInstance(ctx.exception, BlockingIOError)
                self.assertEqual(ctx.exception.errno, errno.EBADF)

        # POSIX branch: EBADF must NOT be converted into BlockingIOError either
        fake_fcntl = types.SimpleNamespace(
            LOCK_EX=2,
            LOCK_SH=1,
            LOCK_NB=4,
            LOCK_UN=8,
            flock=mock.Mock(side_effect=OSError(errno.EBADF, "Bad file descriptor")),
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ebadf_posix.lock"
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", False),
                mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}),
                open(p, "a+", encoding="utf-8") as fh,
            ):
                with self.assertRaises(OSError) as ctx2:
                    with platform_compat.file_lock(fh, exclusive=True, non_blocking=True):
                        pass
                self.assertNotIsInstance(ctx2.exception, BlockingIOError)
                self.assertEqual(ctx2.exception.errno, errno.EBADF)

    def test_atomic_write_and_replace_windows_retry_and_posix_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            real_replace = os.replace

            # 1. Windows: transient PermissionError retries and succeeds
            target_win = td_path / "state_win.json"
            attempts = {"count": 0}

            def flaky_replace(src, dst):
                attempts["count"] += 1
                if attempts["count"] <= 2:
                    raise PermissionError(errno.EACCES, "Transient AV scan lock")
                return real_replace(src, dst)

            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("os.replace", side_effect=flaky_replace),
                mock.patch("time.sleep") as sleep_mock,
            ):
                platform_compat.atomic_write_text(target_win, '{"msg":"你好🚀"}\n', retries=5)

            self.assertEqual(attempts["count"], 3)
            self.assertEqual(sleep_mock.call_count, 2)
            self.assertEqual(target_win.read_text(encoding="utf-8"), '{"msg":"你好🚀"}\n')
            self.assertEqual(list(td_path.glob("*.tmp")), [])

            # 2. Windows: exhausted retries propagate PermissionError and remove temp file
            target_fail = td_path / "fail_win.json"
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("os.replace", side_effect=PermissionError(errno.EACCES, "Always locked")),
                mock.patch("time.sleep") as sleep_mock2,
            ):
                with self.assertRaises(PermissionError):
                    platform_compat.atomic_write_text(target_fail, "data", retries=3)
            self.assertEqual(sleep_mock2.call_count, 3)
            self.assertFalse(target_fail.exists())
            self.assertEqual(list(td_path.glob("*.tmp")), [])

            # 3. POSIX: PermissionError fails fast with ZERO retries/sleeps and cleans up temp file
            target_posix = td_path / "fail_posix.json"
            posix_attempts = {"count": 0}

            def perm_denied(_src, _dst):
                posix_attempts["count"] += 1
                raise PermissionError(errno.EACCES, "Read-only directory")

            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", False),
                mock.patch("os.replace", side_effect=perm_denied),
                mock.patch("time.sleep") as sleep_mock3,
            ):
                with self.assertRaises(PermissionError):
                    platform_compat.atomic_write_text(target_posix, "data", retries=5)
            self.assertEqual(posix_attempts["count"], 1)
            self.assertEqual(sleep_mock3.call_count, 0)
            self.assertFalse(target_posix.exists())
            self.assertEqual(list(td_path.glob("*.tmp")), [])

    def test_safe_chmod_skips_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "secret.env"
            p.write_text("KEY=1\n", encoding="utf-8")
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("os.chmod", side_effect=AssertionError("os.chmod must not run on Windows")),
            ):
                platform_compat.safe_chmod(p, 0o600)

    def test_subprocess_hidden_kwargs_win32_flags_and_utf8_env(self) -> None:
        win_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        win_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        win_detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        win_use_show = getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        win_sw_hide = getattr(subprocess, "SW_HIDE", 0)

        with mock.patch.object(platform_compat, "IS_WINDOWS", True):
            short_kw = platform_compat.subprocess_hidden_kwargs(detached=False)
            self.assertEqual(short_kw["creationflags"], win_no_window)
            self.assertEqual(short_kw["creationflags"] & win_detached_process, 0)
            if hasattr(subprocess, "STARTUPINFO"):
                self.assertIn("startupinfo", short_kw)
                self.assertTrue(short_kw["startupinfo"].dwFlags & win_use_show)
                self.assertEqual(short_kw["startupinfo"].wShowWindow, win_sw_hide)

            detached_kw = platform_compat.subprocess_hidden_kwargs(detached=True)
            self.assertEqual(detached_kw["creationflags"], win_no_window | win_new_group)
            self.assertNotIn("start_new_session", detached_kw)
            # Win32 forbids combining DETACHED_PROCESS with CREATE_NO_WINDOW
            self.assertEqual(detached_kw["creationflags"] & win_detached_process, 0)
            if hasattr(subprocess, "STARTUPINFO"):
                self.assertIn("startupinfo", detached_kw)
                self.assertTrue(detached_kw["startupinfo"].dwFlags & win_use_show)
                self.assertEqual(detached_kw["startupinfo"].wShowWindow, win_sw_hide)

        with mock.patch.object(platform_compat, "IS_WINDOWS", False):
            self.assertEqual(platform_compat.subprocess_hidden_kwargs(detached=False), {})
            self.assertEqual(platform_compat.subprocess_hidden_kwargs(detached=True), {"start_new_session": True})

        base = {"EXISTING": "1"}
        env = platform_compat.utf8_env(base)
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(env["EXISTING"], "1")
        self.assertNotIn("PYTHONUTF8", base)

    def test_find_venv_python_pythonw_and_lark_cli_windows_layout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. .venv/Scripts/python.exe preferred on Windows
            lx1 = root / "LarkAgentX"
            py_scripts = lx1 / ".venv" / "Scripts" / "python.exe"
            py_scripts.parent.mkdir(parents=True, exist_ok=True)
            py_scripts.write_text("", encoding="utf-8")

            # 2. Fallback to venv/Scripts/python.exe
            lx2 = root / "LarkAgentX_alt"
            py_scripts2 = lx2 / "venv" / "Scripts" / "python.exe"
            py_scripts2.parent.mkdir(parents=True, exist_ok=True)
            py_scripts2.write_text("", encoding="utf-8")

            # 3. pythonw.exe sibling lookup & fallback
            py_dir = root / "Python312"
            py_exe = py_dir / "python.exe"
            pyw_exe = py_dir / "pythonw.exe"
            py_dir.mkdir(parents=True, exist_ok=True)
            py_exe.write_text("", encoding="utf-8")
            pyw_exe.write_text("", encoding="utf-8")

            py_only_dir = root / "PythonOnly"
            py_only_exe = py_only_dir / "python.exe"
            py_only_dir.mkdir(parents=True, exist_ok=True)
            py_only_exe.write_text("", encoding="utf-8")

            # 4. %APPDATA%\npm\lark-cli.cmd lookup
            appdata = root / "AppData" / "Roaming"
            npm_cli = appdata / "npm" / "lark-cli.cmd"
            npm_cli.parent.mkdir(parents=True, exist_ok=True)
            npm_cli.write_text("@echo off\n", encoding="utf-8")

            with mock.patch.object(platform_compat, "IS_WINDOWS", True):
                self.assertEqual(platform_compat.find_venv_python(lx1), py_scripts)
                self.assertEqual(platform_compat.find_venv_python(lx2), py_scripts2)
                self.assertEqual(platform_compat.find_venv_python(root / "missing"), Path(sys.executable))
                self.assertIsNone(platform_compat.find_existing_venv_python(root / "missing"))

                self.assertEqual(platform_compat.find_pythonw(py_exe), pyw_exe)
                self.assertEqual(platform_compat.find_pythonw(py_only_exe), py_only_exe)

                with (
                    mock.patch("shutil.which", return_value=None),
                    mock.patch.dict(
                        os.environ,
                        {"APPDATA": str(appdata), "LOCALAPPDATA": str(root / "Local"), "USERPROFILE": str(root)},
                        clear=False,
                    ),
                ):
                    self.assertEqual(platform_compat.find_lark_cli(), str(npm_cli))

                with (
                    mock.patch("shutil.which", return_value=None),
                    mock.patch.dict(
                        os.environ,
                        {"APPDATA": str(root / "EmptyAppData"), "LOCALAPPDATA": str(root / "EmptyLocal"), "USERPROFILE": str(root / "EmptyUser")},
                        clear=False,
                    ),
                ):
                    self.assertIsNone(platform_compat.find_lark_cli())

    def test_posix_venv_symlink_detected_by_find_venv_and_doctor(self) -> None:
        if sys.platform == "win32":
            self.skipTest("POSIX symlink venv layout test")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            larkx_dir = root / "LarkAgentX"
            venv_bin = larkx_dir / ".venv" / "bin"
            venv_bin.mkdir(parents=True, exist_ok=True)
            venv_py = venv_bin / "python"
            os.symlink(sys.executable, venv_py)

            cfg_path = state_dir / "config.json"
            env_path = state_dir / ".env"
            cfg_path.write_text(json.dumps({"listener": {}}), encoding="utf-8")
            env_path.write_text(f"LARKX_DIR={larkx_dir}\n", encoding="utf-8")

            with mock.patch.object(platform_compat, "IS_WINDOWS", False):
                self.assertEqual(platform_compat.find_existing_venv_python(larkx_dir), venv_py)
                self.assertEqual(platform_compat.find_venv_python(larkx_dir), venv_py)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = setup_mod.run_doctor(state_dir, cfg_path, env_path)
            self.assertEqual(rc, 0)
            self.assertIn("[OK  ] LarkAgentX checkout", buf.getvalue())

    def test_open_ro_db_with_spaces_in_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spaced_dir = Path(td) / "Feishu Data Dir 飞书"
            spaced_dir.mkdir(parents=True, exist_ok=True)
            db_path = spaced_dir / "messages.db"

            con = sqlite3.connect(str(db_path))
            con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
            con.execute("INSERT INTO messages (content) VALUES ('hello windows')")
            con.commit()
            con.close()

            uri = platform_compat.sqlite_ro_uri(db_path)
            self.assertTrue(uri.startswith("file://"))
            self.assertTrue(uri.endswith("?mode=ro"))
            self.assertIn("%20", uri)

            ro_con = larkx_watch.open_ro_db(db_path)
            try:
                row = ro_con.execute("SELECT content FROM messages").fetchone()
                self.assertEqual(row["content"], "hello windows")
                with self.assertRaises(sqlite3.OperationalError):
                    ro_con.execute("INSERT INTO messages (content) VALUES ('should fail')")
            finally:
                ro_con.close()

    def test_windows_listener_strict_argv_matching_and_agent_detection(self) -> None:
        win_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        cim_list = [
            # Valid receive-only python -m larkx.cli listen (with interpreter flags)
            {
                "ProcessId": 1001,
                "Name": "python.exe",
                "ExecutablePath": r"C:\Users\alice\LarkAgentX\.venv\Scripts\python.exe",
                "CommandLine": r'"C:\Users\alice\LarkAgentX\.venv\Scripts\python.exe" -X utf8 -u -m larkx.cli listen',
            },
            # Quoted "--agent" must be caught as has_agent=True
            {
                "ProcessId": 1002,
                "Name": "python.exe",
                "ExecutablePath": r"C:\Users\alice\LarkAgentX\.venv\Scripts\python.exe",
                "CommandLine": r'"C:\Users\alice\LarkAgentX\.venv\Scripts\python.exe" -m larkx.cli listen "--agent"',
            },
            # --agent=xxx form must be caught as has_agent=True
            {
                "ProcessId": 1003,
                "Name": "pythonw.exe",
                "ExecutablePath": r"C:\Users\alice\LarkAgentX\.venv\Scripts\pythonw.exe",
                "CommandLine": r'"C:\Users\alice\LarkAgentX\.venv\Scripts\pythonw.exe" -m larkx.cli listen --agent=openai',
            },
            # Direct lark.exe listen with quoted --agent=codex
            {
                "ProcessId": 1004,
                "Name": "lark.exe",
                "ExecutablePath": r"C:\Users\alice\LarkAgentX\.venv\Scripts\lark.exe",
                "CommandLine": r'"C:\Users\alice\LarkAgentX\.venv\Scripts\lark.exe" listen "--agent=codex"',
            },
            # Wrapper PowerShell parent MUST NOT match!
            {
                "ProcessId": 1005,
                "Name": "powershell.exe",
                "ExecutablePath": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "CommandLine": r'powershell.exe -NoProfile -Command "python.exe -m larkx.cli listen"',
            },
            # Wrapper cmd.exe parent MUST NOT match!
            {
                "ProcessId": 1006,
                "Name": "cmd.exe",
                "ExecutablePath": r"C:\Windows\System32\cmd.exe",
                "CommandLine": r'cmd.exe /c "C:\LarkAgentX\.venv\Scripts\python.exe" -m larkx.cli listen',
            },
            # python -c snippet mentioning larkx.cli listen MUST NOT match!
            {
                "ProcessId": 1007,
                "Name": "python.exe",
                "ExecutablePath": r"C:\Python312\python.exe",
                "CommandLine": r'python.exe -c "print(\"larkx.cli listen\")"',
            },
            # larkx_watch.py MUST NOT match!
            {
                "ProcessId": 1008,
                "Name": "python.exe",
                "ExecutablePath": r"C:\Python312\python.exe",
                "CommandLine": r'python.exe C:\repo\scripts\larkx_watch.py watch --inbox',
            },
        ]
        captured_kwargs: dict = {}

        def fake_ps_list(cmd, **kwargs):
            captured_kwargs.update(kwargs)
            return mock.Mock(returncode=0, stdout=json.dumps(cim_list), stderr="")

        with (
            mock.patch.object(platform_compat, "IS_WINDOWS", True),
            mock.patch("subprocess.run", side_effect=fake_ps_list),
        ):
            procs = larkx_watch.find_listener_procs()

        by_pid = {p["pid"]: p for p in procs}
        self.assertEqual(sorted(by_pid.keys()), [1001, 1002, 1003, 1004])
        self.assertFalse(by_pid[1001]["has_agent"])
        self.assertTrue(by_pid[1002]["has_agent"])
        self.assertTrue(by_pid[1003]["has_agent"])
        self.assertTrue(by_pid[1004]["has_agent"])
        self.assertEqual(captured_kwargs.get("creationflags"), win_no_window)

        # Single JSON object returned by PowerShell ConvertTo-Json
        single_obj = {
            "ProcessId": 2001,
            "Name": "python.exe",
            "ExecutablePath": r"C:\LarkAgentX\.venv\Scripts\python.exe",
            "CommandLine": r'C:\LarkAgentX\.venv\Scripts\python.exe -m larkx.cli listen',
        }
        with (
            mock.patch.object(platform_compat, "IS_WINDOWS", True),
            mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=json.dumps(single_obj), stderr="")),
        ):
            procs_single = larkx_watch.find_listener_procs()
        self.assertEqual(len(procs_single), 1)
        self.assertEqual(procs_single[0]["pid"], 2001)
        self.assertFalse(procs_single[0]["has_agent"])

        # POSIX console script wrapper `/path/bin/python /path/bin/lark listen`
        self.assertEqual(
            larkx_watch._classify_listener_proc(
                "/Users/demo/LarkAgentX/.venv/bin/python /Users/demo/LarkAgentX/.venv/bin/lark listen",
                is_windows=False,
            ),
            {"has_agent": False},
        )
        self.assertEqual(
            larkx_watch._classify_listener_proc(
                '/Users/demo/LarkAgentX/.venv/bin/python -m larkx.cli listen "--agent"',
                is_windows=False,
            ),
            {"has_agent": True},
        )
        self.assertIsNone(
            larkx_watch._classify_listener_proc(
                "bash -c 'python3 -m larkx.cli listen'",
                is_windows=False,
            )
        )

    def test_stale_listener_pid_never_triggers_termination(self) -> None:
        """Regression test: when CIM reports no listener, stale listener.pid MUST NOT be terminated."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = mock.Mock(spec=larkx_watch.EnvConfig)
            cfg.pid_path = td_path / "listener.pid"
            cfg.pid_path.write_text(
                json.dumps({"pid": 99999, "exe": r"C:\LarkAgentX\.venv\Scripts\python.exe"}),
                encoding="utf-8",
            )

            buf = io.StringIO()
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")),
                mock.patch.object(platform_compat, "is_pid_alive", return_value=True),
                mock.patch.object(platform_compat, "terminate_pid") as term_mock,
                redirect_stdout(buf),
            ):
                procs = larkx_watch.find_listener_procs(pid_path=cfg.pid_path)
                self.assertEqual(procs, [])

                rc = larkx_watch.cmd_stop_listener(cfg, argparse.Namespace(force=True))

            self.assertEqual(rc, 0)
            term_mock.assert_not_called()
            self.assertEqual(json.loads(buf.getvalue())["status"], "NOT_RUNNING")
            self.assertFalse(cfg.pid_path.exists())

            # Even when CIM query fails (returncode=1), never blindly kill unverified PID from pidfile
            cfg.pid_path.write_text(json.dumps({"pid": 88888}), encoding="utf-8")
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="", stderr="cim failed")),
                mock.patch.object(platform_compat, "is_pid_alive", return_value=True),
                mock.patch.object(platform_compat, "terminate_pid") as term_mock2,
            ):
                self.assertEqual(larkx_watch.find_listener_procs(pid_path=cfg.pid_path), [])
                term_mock2.assert_not_called()

    def test_windows_cmd_stop_listener_uses_taskkill_and_cleans_pidfile(self) -> None:
        win_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg = mock.Mock(spec=larkx_watch.EnvConfig)
            cfg.pid_path = td_path / "listener.pid"
            cfg.pid_path.write_text(json.dumps({"pid": 4001}), encoding="utf-8")

            taskkill_cmds: list[list[str]] = []
            taskkill_flags: list[int] = []

            def fake_taskkill(cmd, **kwargs):
                taskkill_cmds.append(cmd)
                taskkill_flags.append(kwargs.get("creationflags", 0))
                return mock.Mock(returncode=0, stdout="SUCCESS", stderr="")

            find_seq = [
                [{"pid": 4001, "cmd": "python -m larkx.cli listen", "has_agent": False}],
                [{"pid": 4001, "cmd": "python -m larkx.cli listen", "has_agent": False}],
                [],
            ]
            alive_seq = iter([True, False])

            buf = io.StringIO()
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch.object(larkx_watch, "find_listener_procs", side_effect=find_seq),
                mock.patch.object(platform_compat, "is_pid_alive", side_effect=lambda _pid: next(alive_seq, False)),
                mock.patch("subprocess.run", side_effect=fake_taskkill),
                mock.patch("time.sleep"),
                redirect_stdout(buf),
            ):
                rc = larkx_watch.cmd_stop_listener(cfg, argparse.Namespace(force=True))

            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(out["stopped_pids"], [4001])
            self.assertEqual(out["killed_pids"], [4001])
            self.assertEqual(out["remaining_pids"], [])
            self.assertFalse(cfg.pid_path.exists())
            self.assertEqual(taskkill_cmds[0], ["taskkill", "/PID", "4001", "/T"])
            self.assertEqual(taskkill_cmds[1], ["taskkill", "/PID", "4001", "/T", "/F"])
            self.assertTrue(all(f == win_no_window for f in taskkill_flags))

    def test_daemon_state_dir_isolates_lock_cursor_and_queue_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_state = (Path(td) / "custom state dir").resolve()
            captured_paths: dict[str, Path] = {}

            def fake_loop(_args, paths=None):
                assert paths is not None
                captured_paths.update(paths)
                return 0

            argv = ["feishu_inbox_daemon.py", "--state-dir", str(custom_state)]
            orig_env = os.environ.get("FEISHU_AVATAR_STATE_DIR")
            try:
                with (
                    mock.patch.object(sys, "argv", argv),
                    mock.patch.object(feishu_inbox_daemon, "_run_daemon_loop", side_effect=fake_loop),
                ):
                    rc = feishu_inbox_daemon.main()
            finally:
                if orig_env is None:
                    os.environ.pop("FEISHU_AVATAR_STATE_DIR", None)
                else:
                    os.environ["FEISHU_AVATAR_STATE_DIR"] = orig_env

            self.assertEqual(rc, 0)
            self.assertTrue((custom_state / "daemon.lock").is_file())
            self.assertEqual(captured_paths["lock_file"], custom_state / "daemon.lock")
            self.assertEqual(captured_paths["cursor_file"], custom_state / "cursor.json")
            self.assertEqual(captured_paths["queue_file"], custom_state / "inbox-queue.jsonl")
            self.assertEqual(captured_paths["push_state_file"], custom_state / "lane-push-state.json")
            self.assertEqual(captured_paths["reaction_cursor_file"], custom_state / "reaction-cursor.json")
            self.assertEqual(captured_paths["backfill_state_file"], custom_state / "backfill-state.json")

            lanes, _, _ = feishu_inbox_daemon._build_lanes(
                {}, custom_state / "webhook.json", state_dir=custom_state
            )
            self.assertEqual(lanes["main_inbox"]["queue_file"], custom_state / "inbox-queue.jsonl")
            self.assertEqual(lanes["main_inbox"]["processed_cursor_file"], custom_state / "processed_cursor.json")

    def test_daemon_pythonw_uncaught_exception_writes_traceback_to_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_state = (Path(td) / "pyw-state").resolve()
            argv = ["feishu_inbox_daemon.py", "--state-dir", str(custom_state)]
            orig_env = os.environ.get("FEISHU_AVATAR_STATE_DIR")
            try:
                with (
                    mock.patch.object(sys, "argv", argv),
                    mock.patch.object(sys, "stdout", None),
                    mock.patch.object(sys, "stderr", None),
                    mock.patch.object(
                        feishu_inbox_daemon,
                        "_run_daemon_loop",
                        side_effect=RuntimeError("boom_in_pythonw"),
                    ),
                ):
                    rc = feishu_inbox_daemon.main()
                    self.assertIsNone(sys.stdout)
                    self.assertIsNone(sys.stderr)
            finally:
                if orig_env is None:
                    os.environ.pop("FEISHU_AVATAR_STATE_DIR", None)
                else:
                    os.environ["FEISHU_AVATAR_STATE_DIR"] = orig_env

            self.assertEqual(rc, 1)
            log_file = custom_state / "daemon.log"
            self.assertTrue(log_file.is_file())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn("FATAL unhandled exception", log_text)
            self.assertIn("Traceback (most recent call last)", log_text)
            self.assertIn("RuntimeError: boom_in_pythonw", log_text)

    def test_setup_doctor_and_wizard_under_windows_simulation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            larkx_dir = root / "LarkAgentX"
            win_venv_py = larkx_dir / ".venv" / "Scripts" / "python.exe"
            win_venv_py.parent.mkdir(parents=True, exist_ok=True)
            win_venv_py.write_text("", encoding="utf-8")

            argv = [
                "setup.py",
                "--state-dir",
                str(state_dir),
                "--non-interactive",
                "--owner-name",
                "WinUser",
                "--larkx-dir",
                str(larkx_dir),
                "--install-launchagent",
            ]
            buf_setup = io.StringIO()
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("os.chmod", side_effect=AssertionError("os.chmod must not run on Windows")),
                mock.patch.object(sys, "argv", argv),
                redirect_stdout(buf_setup),
            ):
                rc_setup = setup_mod.main()

            self.assertEqual(rc_setup, 0)
            setup_out = buf_setup.getvalue()
            self.assertIn("register-windows-task.ps1", setup_out)
            self.assertIn("not applicable on Windows", setup_out)
            self.assertTrue((state_dir / "config.json").is_file())
            self.assertTrue((state_dir / ".env").is_file())
            self.assertTrue((state_dir / "webhook.json").is_file())

            buf_doc = io.StringIO()
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch("os.chmod", side_effect=AssertionError("os.chmod must not run on Windows")),
                redirect_stdout(buf_doc),
            ):
                rc_doc = setup_mod.run_doctor(state_dir, state_dir / "config.json", state_dir / ".env")

            self.assertEqual(rc_doc, 0)
            doc_out = buf_doc.getvalue()
            self.assertIn("[OK  ] Config JSON", doc_out)
            self.assertIn("[OK  ] LarkAgentX checkout", doc_out)
            self.assertIn("python.exe", doc_out)

    def test_import_core_modules_without_fcntl(self) -> None:
        probe = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "sys.modules['fcntl'] = None\n"
            "for mod in (\n"
            "    'platform_compat',\n"
            "    'avatar_paths',\n"
            "    'richtext_md',\n"
            "    'larkx_watch',\n"
            "    'decision_gate',\n"
            "    'router_state',\n"
            "    'feishu_reply',\n"
            "    'feishu_inbox_daemon',\n"
            "    'setup',\n"
            "):\n"
            "    __import__(mod)\n"
            "print('ALL_IMPORTED_WITHOUT_FCNTL')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=platform_compat.utf8_env(),
            timeout=20,
            **platform_compat.subprocess_hidden_kwargs(),
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("ALL_IMPORTED_WITHOUT_FCNTL", proc.stdout)

    def test_register_windows_task_schtasks_run_exit_code_propagation(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        task_ps1 = repo_root / "deploy" / "register-windows-task.ps1"
        install_ps1 = repo_root / "scripts" / "install.ps1"

        # 1. Static contract checks across all platforms
        task_text = task_ps1.read_text(encoding="utf-8")
        install_text = install_ps1.read_text(encoding="utf-8")
        self.assertNotIn("Write-Error", task_text)
        self.assertNotIn("Write-Error", install_text)
        self.assertIn("function Invoke-Schtasks", task_text)
        self.assertIn('$ErrorActionPreference = "Continue"', task_text)
        self.assertIn("function Invoke-NativeCommand", install_text)
        self.assertIn('$ErrorActionPreference = "Continue"', install_text)
        self.assertIn("exit $runExitCode", task_text)
        self.assertIn("[Console]::Error.WriteLine", task_text)
        self.assertIn("--state-dir", task_text)
        self.assertIn("--log-file", task_text)

        xml_start = task_text.index("<?xml")
        xml_end = task_text.index("</Task>") + len("</Task>")
        ET.fromstring(task_text[xml_start:xml_end])

        # 2. Live PowerShell execution on Windows CI:
        #    (a) /Create -> 0, /Run -> stderr + exit 5 => process exit code MUST be 5
        #    (b) -Uninstall: /End -> stderr + exit 1, /Delete -> 0 => MUST proceed to /Delete and exit 0
        if sys.platform != "win32":
            return

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            state_dir = td_path / "My State Dir"
            stub_cmd = td_path / "fake_schtasks.cmd"
            stub_cmd.write_text(
                "@echo off\n"
                'if /I "%~1"=="/Create" (\n'
                "  echo SUCCESS: Task created.\n"
                "  exit /b 0\n"
                ")\n"
                'if /I "%~1"=="/Run" (\n'
                "  echo ERROR: Access is denied. 1>&2\n"
                "  exit /b 5\n"
                ")\n"
                'if /I "%~1"=="/End" (\n'
                "  echo ERROR: The task is not currently running. 1>&2\n"
                "  exit /b 1\n"
                ")\n"
                'if /I "%~1"=="/Delete" (\n'
                "  echo SUCCESS: Task deleted.\n"
                "  exit /b 0\n"
                ")\n"
                "exit /b 0\n",
                encoding="utf-8",
                newline="\r\n",
            )
            env = platform_compat.utf8_env()
            env["FEISHU_AVATAR_SCHTASKS_BIN"] = str(stub_cmd)
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(task_ps1),
                    "-Install",
                    "-UseSchtasks",
                    "-TaskName",
                    "FeishuAIAvatarTestStub",
                    "-PythonPath",
                    sys.executable,
                    "-StateDir",
                    str(state_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
                **platform_compat.subprocess_hidden_kwargs(),
            )
            self.assertEqual(
                proc.returncode,
                5,
                msg=f"expected exit code 5 from schtasks /Run, got {proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )
            self.assertIn("exit code 5", proc.stderr)

            proc_uninst = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(task_ps1),
                    "-Uninstall",
                    "-UseSchtasks",
                    "-TaskName",
                    "FeishuAIAvatarTestStub",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
                **platform_compat.subprocess_hidden_kwargs(),
            )
            self.assertEqual(
                proc_uninst.returncode,
                0,
                msg=f"expected -Uninstall to continue after /End stderr and succeed, got {proc_uninst.returncode}\nstdout={proc_uninst.stdout}\nstderr={proc_uninst.stderr}",
            )
            self.assertIn("Deleted task", proc_uninst.stdout)


if __name__ == "__main__":
    unittest.main()
