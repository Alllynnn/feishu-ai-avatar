#!/usr/bin/env python3
"""Regression unit tests for Windows 11 + upstream larkx 2.1.0 deployment hardening.

Covers:
1. Upstream larkx 2.1.0 graceful health degradation (no listener_health.json -> no false restart
   after 180s; still restarts on exit, AUTH_EXPIRED log, or stale existing health file).
2. feishu_inbox_daemon.py loading & hot-reloading listener.mention_names from config.json.
3. Three-stage live_chat_guard strict-after semantics (`only_block_after_message=True`):
   - Owner spoke BEFORE colleague's new P2P follow-up -> NOT blocked;
   - Owner spoke AFTER colleague's message -> blocked across daemon/router/feishu_reply (exit 2);
   - Debounce flush re-check forwards config-level owner_command_chat_ids.
4. Windows windowless execution hardening:
   - subprocess_hidden_kwargs() sets STARTUPINFO(STARTF_USESHOWWINDOW + SW_HIDE) without DETACHED_PROCESS;
   - cmd_ensure_listener prefers pythonw.exe on Windows and defaults --wait-secs to 25.0;
   - Elevated Administrator warning in setup.py --doctor and PowerShell scripts.
5. decision_gate.py system notification filtering (`Pin了` + custom ignored_senders/system_bot_names),
   setup.py detect_larkx_capabilities (upstream standard vs enhanced), and conflicting legacy automation scan.
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_gate  # noqa: E402
import feishu_inbox_daemon  # noqa: E402
import feishu_reply  # noqa: E402
import larkx_watch  # noqa: E402
import platform_compat  # noqa: E402
import router_state  # noqa: E402
import setup as setup_mod  # noqa: E402


def _make_messages_db(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            msg_id TEXT UNIQUE,
            chat_id TEXT,
            chat_name TEXT,
            chat_type INTEGER,
            scope TEXT,
            position INTEGER,
            root_id TEXT,
            parent_id TEXT,
            anchor TEXT,
            sender_id TEXT,
            sender_name TEXT,
            direction TEXT,
            msg_type INTEGER,
            msg_type_name TEXT,
            create_time INTEGER,
            stored_at TEXT,
            content TEXT
        );
        """
    )
    con.commit()
    return con


def _insert_msg(
    con: sqlite3.Connection,
    *,
    msg_id: str,
    chat_id: str,
    chat_name: str = "Colleague",
    chat_type: int = 1,
    scope: str = "chat",
    position: int = 1,
    root_id: str = "",
    parent_id: str = "",
    anchor: str = "",
    sender_id: str = "u_colleague",
    sender_name: str = "Colleague",
    direction: str = "in",
    msg_type: int = 4,
    msg_type_name: str = "TEXT",
    create_time: int,
    content: str = "hello",
) -> int:
    cur = con.execute(
        """
        INSERT INTO messages (
            msg_id, chat_id, chat_name, chat_type, scope, position,
            root_id, parent_id, anchor, sender_id, sender_name, direction,
            msg_type, msg_type_name, create_time, stored_at, content
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)
        """,
        (
            msg_id,
            chat_id,
            chat_name,
            chat_type,
            scope,
            position,
            root_id,
            parent_id,
            anchor,
            sender_id,
            sender_name,
            direction,
            msg_type,
            msg_type_name,
            int(create_time),
            content,
        ),
    )
    con.commit()
    return int(cur.lastrowid)


class TestDeploymentHardening(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. Upstream larkx 2.1.0 health degradation + example config + mention_names
    # ------------------------------------------------------------------
    def test_upstream_larkx_missing_health_file_no_false_restart_after_180s(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            health_path = td_path / "listener_health.json"  # intentionally absent (upstream larkx 2.1.0)
            log_path = td_path / "listen.log"
            log_path.write_text("2026-12-09 00:00:00 | INFO | WS 已连接\n", encoding="utf-8")

            # Running for >600s without listener_health.json -> MUST stay healthy (no false restart!)
            res_alive = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 1234, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
                health_file_seen=False,
            )
            self.assertTrue(res_alive["healthy"])
            self.assertEqual(res_alive["action"], "ok")
            self.assertEqual(res_alive["reason"], "process_alive_no_health_file")

            # Process exited -> MUST start
            res_down = feishu_inbox_daemon._assess_listener_health(
                [],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
            )
            self.assertFalse(res_down["healthy"])
            self.assertEqual(res_down["action"], "start")

            # Recent AUTH_EXPIRED in listen.log -> MUST restart even without listener_health.json
            recent_ts = datetime.fromtimestamp(now - 15).strftime("%Y-%m-%d %H:%M:%S")
            log_path.write_text(f"{recent_ts} | ERROR | AuthExpired: session invalid\n", encoding="utf-8")
            res_auth = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 1234, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
                health_file_seen=False,
            )
            self.assertFalse(res_auth["healthy"])
            self.assertEqual(res_auth["action"], "restart")
            self.assertEqual(res_auth["reason"], "auth_expired_in_log")

            # Existing stale listener_health.json -> MUST still trigger restart
            log_path.write_text("2026-12-09 00:00:00 | INFO | WS 已连接\n", encoding="utf-8")
            health_path.write_text(
                json.dumps(
                    {
                        "pid": 1234,
                        "state": "connected",
                        "updated_at": now - 300,
                        "connected_at": now - 600,
                        "last_heartbeat_ok_ts": now - 300,
                        "last_frame_ts": now - 300,
                    }
                ),
                encoding="utf-8",
            )
            res_stale = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 1234, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
                health_file_seen=True,
            )
            self.assertFalse(res_stale["healthy"])
            self.assertEqual(res_stale["action"], "restart")
            self.assertIn("heartbeat_stale", res_stale["reason"])

    def test_example_config_defaults_safe_for_upstream_larkx(self) -> None:
        example_path = REPO_ROOT / "config" / "feishu-inbox-config.example.json"
        cfg = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertFalse(cfg["listener"]["incremental_backfill"]["enabled"])
        self.assertFalse(cfg["reaction_watch"]["fallback_poll"]["enabled"])
        self.assertTrue(cfg["listener"]["health_check"]["enabled"])
        self.assertTrue(cfg["permissions"]["live_chat_guard"]["only_block_after_message"])
        self.assertIn("Pin了", cfg["decision_gate"]["system_ignore_names"])

    def test_daemon_loads_and_reloads_listener_mention_names_from_config(self) -> None:
        cfg_a = {"listener": {"owner_name": "Alice", "mention_names": ["Alice", "爱丽丝"]}}
        self.assertEqual(feishu_inbox_daemon._resolve_mention_names([], cfg_a), ["Alice", "爱丽丝"])

        # Hot-reload: config updated -> new list returned immediately
        cfg_b = {"listener": {"owner_name": "Alice", "mention_names": ["Alice", "小爱"]}}
        self.assertEqual(feishu_inbox_daemon._resolve_mention_names([], cfg_b), ["Alice", "小爱"])

        # Fallback to owner_name when mention_names is empty
        cfg_fallback = {"listener": {"owner_name": "Bob", "mention_names": []}}
        self.assertEqual(feishu_inbox_daemon._resolve_mention_names([], cfg_fallback), ["Bob"])

        # Placeholder YourName is not used as fallback
        cfg_placeholder = {"listener": {"owner_name": "YourName", "mention_names": []}}
        self.assertEqual(feishu_inbox_daemon._resolve_mention_names([], cfg_placeholder), [])

        # Explicit CLI --mention-name takes precedence
        self.assertEqual(feishu_inbox_daemon._resolve_mention_names(["OverrideName"], cfg_a), ["OverrideName"])

        # End-to-end DB query using resolved mention_names matches group @mention
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "messages.db"
            con = _make_messages_db(db_path)
            try:
                now = int(time.time())
                _insert_msg(
                    con,
                    msg_id="grp_m1",
                    chat_id="g_100",
                    chat_name="Dev Group",
                    chat_type=2,
                    sender_id="u_2",
                    sender_name="Charlie",
                    direction="in",
                    create_time=now - 5,
                    content="@爱丽丝 帮忙看一下线上日志",
                )
            finally:
                con.close()

            mentions = feishu_inbox_daemon._resolve_mention_names([], cfg_a)
            rows, _ = larkx_watch._query_new_rows(
                db_path,
                0,
                chat_ids=[],
                direction="in",
                my_uid="u_owner",
                inbox=True,
                mention_names=mentions,
            )
            self.assertEqual([r["msg_id"] for r in rows], ["grp_m1"])

    # ------------------------------------------------------------------
    # 2. Three-stage live_chat_guard strict-after semantics & owner_command_chat_ids
    # ------------------------------------------------------------------
    def test_live_chat_guard_three_stages_owner_before_vs_after_followup(self) -> None:
        now = int(time.time())
        p2p_chat = "p2p_chat_001"
        owner_dm_chat = "owner_dm_999"

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "messages.db"
            ai_sent_path = td_path / "ai_sent_msg_ids.txt"
            con = _make_messages_db(db_path)
            env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
            env_cfg.db_path = db_path
            env_cfg.my_user_id.return_value = "u_owner"

            try:
                # 10s ago: Owner manually sent a message in P2P chat
                _insert_msg(
                    con,
                    msg_id="m_owner_before",
                    chat_id=p2p_chat,
                    chat_name="Bob",
                    chat_type=1,
                    sender_id="u_owner",
                    sender_name="Owner",
                    direction="out",
                    create_time=now - 10,
                    content="好的，我先看一下",
                )
                # Now: Colleague sends a brand-new follow-up question in P2P chat
                followup_row_id = _insert_msg(
                    con,
                    msg_id="m_colleague_followup",
                    chat_id=p2p_chat,
                    chat_name="Bob",
                    chat_type=1,
                    sender_id="u_bob",
                    sender_name="Bob",
                    direction="in",
                    create_time=now,
                    content="顺便帮我看一下报错截图里的 500 错误",
                )

                ev_followup = {
                    "id": followup_row_id,
                    "msg_id": "m_colleague_followup",
                    "create_time": now,
                    "time": larkx_watch.format_ts(now),
                    "chat_id": p2p_chat,
                    "chat_name": "Bob",
                    "chat_type": "P2P",
                    "sender_id": "u_bob",
                    "sender_name": "Bob",
                    "direction": "in",
                    "root_id": "",
                    "gate": {"category": "work_issue"},
                }

                with mock.patch.object(larkx_watch, "AI_SENT_IDS_FILE", ai_sent_path):
                    # Stage 1 (larkx_watch core): owner spoke BEFORE followup -> MUST NOT block!
                    g_core = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=p2p_chat,
                        quote_id="m_colleague_followup",
                        effective_root_id=None,
                        reply_in_thread=False,
                        live_guard_secs=180,
                        reply_to_msg_id="m_colleague_followup",
                        only_block_after_message=True,
                    )
                    self.assertIsNone(g_core)

                    # When no target message reference is supplied, falls back to recency window -> BLOCKS
                    g_noref = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=p2p_chat,
                        quote_id=None,
                        effective_root_id=None,
                        reply_in_thread=False,
                        live_guard_secs=180,
                        reply_to_msg_id=None,
                        only_block_after_message=True,
                    )
                    self.assertIsNotNone(g_noref)
                    self.assertEqual(g_noref["aborted"], "live_chat_guard")

                    # When only_block_after_message=False, falls back to recency window -> BLOCKS
                    g_legacy = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=p2p_chat,
                        quote_id="m_colleague_followup",
                        effective_root_id=None,
                        reply_in_thread=False,
                        live_guard_secs=180,
                        reply_to_msg_id="m_colleague_followup",
                        only_block_after_message=False,
                    )
                    self.assertIsNotNone(g_legacy)

                    # Stage 2 (router_state): owner spoke BEFORE followup -> NOT blocked
                    r_check = router_state.check_event_live_chat_guard(
                        env_cfg, ev_followup, live_guard_secs=180, only_block_after_message=True
                    )
                    self.assertFalse(r_check["blocked"])

                    # Stage 3 (daemon flush re-check): NOT blocked
                    bot_info = decision_gate.get_bot_identity({})
                    kept = feishu_inbox_daemon._filter_events_for_flush(
                        [ev_followup],
                        lane_name="main_inbox",
                        cfg=env_cfg,
                        gate_cfg_live={"owner_bot_dm": {"chat_ids": [owner_dm_chat]}},
                        bot_info=bot_info,
                        flush_ai_sent_ids=set(),
                        lcg_enabled=True,
                        lcg_window_secs=180,
                        lcg_only_after=True,
                        log_fn=lambda _m: None,
                    )
                    self.assertEqual(len(kept), 1)

                    # Now owner steps in AFTER colleague's message -> ALL THREE STAGES MUST BLOCK!
                    _insert_msg(
                        con,
                        msg_id="m_owner_after",
                        chat_id=p2p_chat,
                        chat_name="Bob",
                        chat_type=1,
                        sender_id="u_owner",
                        sender_name="Owner",
                        direction="out",
                        create_time=now + 3,
                        content="这个 500 我刚重启服务修好了",
                    )

                    g_after = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=p2p_chat,
                        quote_id="m_colleague_followup",
                        effective_root_id=None,
                        reply_in_thread=False,
                        live_guard_secs=180,
                        reply_to_msg_id="m_colleague_followup",
                        only_block_after_message=True,
                    )
                    self.assertIsNotNone(g_after)
                    self.assertEqual(g_after["aborted"], "live_chat_guard")
                    self.assertEqual(g_after["owner_messages"][0]["msg_id"], "m_owner_after")

                    r_after = router_state.check_event_live_chat_guard(
                        env_cfg, ev_followup, live_guard_secs=180, only_block_after_message=True
                    )
                    self.assertTrue(r_after["blocked"])

                    kept_after = feishu_inbox_daemon._filter_events_for_flush(
                        [ev_followup],
                        lane_name="main_inbox",
                        cfg=env_cfg,
                        gate_cfg_live={"owner_bot_dm": {"chat_ids": [owner_dm_chat]}},
                        bot_info=bot_info,
                        flush_ai_sent_ids=set(),
                        lcg_enabled=True,
                        lcg_window_secs=180,
                        lcg_only_after=True,
                        log_fn=lambda _m: None,
                    )
                    self.assertEqual(kept_after, [])

                    # Stage 3b (larkx_watch.cmd_send --execute): returns exit code 2 when blocked
                    send_args = argparse.Namespace(
                        chat_id=p2p_chat,
                        oc_chat_id=None,
                        backend="larkx",
                        format="plain",
                        title=None,
                        root=None,
                        quote="m_colleague_followup",
                        at=None,
                        no_auto_at=False,
                        live_guard_secs=180,
                        guard_reply_to="m_colleague_followup",
                        guard_after_ts=None,
                        guard_any_recent=False,
                        force_after_owner=False,
                        idempotency_key=None,
                        text="AI reply",
                        text_file=None,
                        text_stdin=False,
                        execute=True,
                    )
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = larkx_watch.cmd_send(env_cfg, send_args)
                    self.assertEqual(rc, 2)
                    self.assertEqual(json.loads(buf.getvalue())["aborted"], "live_chat_guard")

                    # Verify feishu_reply._build_send_cmd forwards --guard-any-recent only when False
                    cmd_default = feishu_reply._build_send_cmd(
                        chat_id=p2p_chat,
                        root=None,
                        quote="m_colleague_followup",
                        at_list=[],
                        fmt="plain",
                        title=None,
                        force_after_owner=False,
                        live_guard_secs=180,
                        execute=True,
                        no_auto_at=False,
                        guard_reply_to="m_colleague_followup",
                        only_block_after_message=True,
                        guard_after_ts=now,
                    )
                    self.assertNotIn("--guard-any-recent", cmd_default)
                    self.assertIn("--guard-after-ts", cmd_default)
                    self.assertIn(str(now), cmd_default)

                    cmd_legacy = feishu_reply._build_send_cmd(
                        chat_id=p2p_chat,
                        root=None,
                        quote="m_colleague_followup",
                        at_list=[],
                        fmt="plain",
                        title=None,
                        force_after_owner=False,
                        live_guard_secs=180,
                        execute=True,
                        no_auto_at=False,
                        guard_reply_to="m_colleague_followup",
                        only_block_after_message=False,
                    )
                    self.assertIn("--guard-any-recent", cmd_legacy)
            finally:
                con.close()

    def test_debounce_flush_recheck_forwards_owner_command_chat_ids(self) -> None:
        now = int(time.time())
        owner_dm_chat = "owner_dm_888"
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "messages.db"
            ai_sent_path = Path(td) / "ai_sent_msg_ids.txt"
            con = _make_messages_db(db_path)
            env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
            env_cfg.db_path = db_path
            try:
                ev_id = _insert_msg(
                    con,
                    msg_id="dm_in_1",
                    chat_id=owner_dm_chat,
                    chat_name="AvatarBot",
                    chat_type=1,
                    sender_id="u_other",
                    sender_name="User",
                    direction="in",
                    create_time=now - 5,
                    content="测试指令",
                )
                # Owner sends another message immediately after in owner_bot_dm chat
                _insert_msg(
                    con,
                    msg_id="dm_out_2",
                    chat_id=owner_dm_chat,
                    chat_name="AvatarBot",
                    chat_type=1,
                    sender_id="u_owner",
                    sender_name="Owner",
                    direction="out",
                    create_time=now,
                    content="补充一句",
                )
                ev = {
                    "id": ev_id,
                    "msg_id": "dm_in_1",
                    "create_time": now - 5,
                    "chat_id": owner_dm_chat,
                    "chat_name": "AvatarBot",
                    "chat_type": "P2P",
                    "sender_id": "u_other",
                    "sender_name": "User",
                    "direction": "in",
                    "gate": {"category": "work_request"},
                }
                gate_cfg_live = {"owner_bot_dm": {"chat_ids": [owner_dm_chat]}}
                bot_info = decision_gate.get_bot_identity(gate_cfg_live)

                with mock.patch.object(larkx_watch, "AI_SENT_IDS_FILE", ai_sent_path):
                    kept = feishu_inbox_daemon._filter_events_for_flush(
                        [ev],
                        lane_name="main_inbox",
                        cfg=env_cfg,
                        gate_cfg_live=gate_cfg_live,
                        bot_info=bot_info,
                        flush_ai_sent_ids=set(),
                        lcg_enabled=True,
                        lcg_window_secs=180,
                        lcg_only_after=True,
                        log_fn=lambda _m: None,
                    )
                # Must NOT be blocked because owner_bot_dm.chat_ids is forwarded as owner_command_chat_ids
                self.assertEqual(len(kept), 1)
                self.assertEqual(kept[0]["msg_id"], "dm_in_1")
            finally:
                con.close()

    # ------------------------------------------------------------------
    # 2b. Blocking fix: millisecond precision & out-of-order SQLite row IDs (4 cases)
    # ------------------------------------------------------------------
    def _run_ms_out_of_order_case(
        self,
        *,
        chat_type: int,
        owner_delta_ms: int,
        owner_inserted_first: bool,
    ) -> tuple[bool, bool]:
        """Insert trigger & owner messages with reversed SQLite row IDs vs millisecond timestamps.

        Returns `(larkx_blocked, router_blocked)`.
        """
        base_ms = int(time.time()) * 1000 - 2000
        trigger_ms = base_ms + 500
        owner_ms = trigger_ms + owner_delta_ms
        chat_id = "p2p_ms_chat" if chat_type == 1 else "grp_ms_chat"
        chat_type_name = "P2P" if chat_type == 1 else "GROUP"
        root_id = "" if chat_type == 1 else "topic_root_100"
        scope = "chat" if chat_type == 1 else "topic"
        pos = 10 if chat_type == 1 else -3

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "messages.db"
            ai_sent_path = td_path / "ai_sent_msg_ids.txt"
            con = _make_messages_db(db_path)
            env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
            env_cfg.db_path = db_path
            env_cfg.my_user_id.return_value = "u_owner"
            try:
                if chat_type == 2:
                    _insert_msg(
                        con,
                        msg_id=root_id,
                        chat_id=chat_id,
                        chat_name="Dev Group",
                        chat_type=2,
                        scope="chat",
                        position=100,
                        sender_id="u_bob",
                        sender_name="Bob",
                        direction="in",
                        create_time=base_ms - 5000,
                        content="话题主消息",
                    )

                def _ins_owner() -> int:
                    return _insert_msg(
                        con,
                        msg_id="7000000000000000102" if owner_delta_ms > 0 else "7000000000000000100",
                        chat_id=chat_id,
                        chat_name="Bob" if chat_type == 1 else "Dev Group",
                        chat_type=chat_type,
                        scope=scope,
                        position=pos,
                        root_id=root_id,
                        parent_id=root_id,
                        anchor=root_id,
                        sender_id="u_owner",
                        sender_name="Owner",
                        direction="out",
                        create_time=owner_ms,
                        content="主人手动发言",
                    )

                def _ins_trigger() -> int:
                    return _insert_msg(
                        con,
                        msg_id="7000000000000000101",
                        chat_id=chat_id,
                        chat_name="Bob" if chat_type == 1 else "Dev Group",
                        chat_type=chat_type,
                        scope=scope,
                        position=pos,
                        root_id=root_id,
                        parent_id=root_id,
                        anchor=root_id,
                        sender_id="u_bob",
                        sender_name="Bob",
                        direction="in",
                        create_time=trigger_ms,
                        content="同事新消息",
                    )

                if owner_inserted_first:
                    owner_row_id = _ins_owner()
                    trigger_row_id = _ins_trigger()
                    self.assertLess(owner_row_id, trigger_row_id)
                else:
                    trigger_row_id = _ins_trigger()
                    owner_row_id = _ins_owner()
                    self.assertGreater(owner_row_id, trigger_row_id)

                # Verify _serialize_event preserves float millisecond precision
                con.row_factory = sqlite3.Row
                trig_row = con.execute("SELECT * FROM messages WHERE id = ?", (trigger_row_id,)).fetchone()
                ev = feishu_inbox_daemon._serialize_event(
                    trig_row,
                    {"layer": "rule", "category": "work_issue", "route_hint": "", "reason": "ok"},
                    db_path,
                )
                self.assertIsInstance(ev["create_time"], float)
                self.assertAlmostEqual(ev["create_time"], trigger_ms / 1000.0, places=3)
                self.assertEqual(ev["chat_type"], chat_type_name)

                with mock.patch.object(larkx_watch, "AI_SENT_IDS_FILE", ai_sent_path):
                    g = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=chat_id,
                        quote_id=None if chat_type == 2 else "7000000000000000101",
                        effective_root_id=root_id or None,
                        reply_in_thread=(chat_type == 2),
                        live_guard_secs=180,
                        reply_to_msg_id="7000000000000000101",
                        only_block_after_message=True,
                    )
                    r = router_state.check_event_live_chat_guard(
                        env_cfg, ev, live_guard_secs=180, only_block_after_message=True
                    )
                return (g is not None), bool(r.get("blocked"))
            finally:
                con.close()

    def test_live_chat_guard_p2p_ms_owner_100ms_later_smaller_row_id_blocks(self) -> None:
        lx_blk, rt_blk = self._run_ms_out_of_order_case(
            chat_type=1, owner_delta_ms=+100, owner_inserted_first=True
        )
        self.assertTrue(lx_blk)
        self.assertTrue(rt_blk)

    def test_live_chat_guard_p2p_ms_owner_100ms_earlier_larger_row_id_allows(self) -> None:
        lx_blk, rt_blk = self._run_ms_out_of_order_case(
            chat_type=1, owner_delta_ms=-100, owner_inserted_first=False
        )
        self.assertFalse(lx_blk)
        self.assertFalse(rt_blk)

    def test_live_chat_guard_group_topic_ms_owner_100ms_later_smaller_row_id_blocks(self) -> None:
        lx_blk, rt_blk = self._run_ms_out_of_order_case(
            chat_type=2, owner_delta_ms=+100, owner_inserted_first=True
        )
        self.assertTrue(lx_blk)
        self.assertTrue(rt_blk)

    def test_live_chat_guard_group_topic_ms_owner_100ms_earlier_larger_row_id_allows(self) -> None:
        lx_blk, rt_blk = self._run_ms_out_of_order_case(
            chat_type=2, owner_delta_ms=-100, owner_inserted_first=False
        )
        self.assertFalse(lx_blk)
        self.assertFalse(rt_blk)

    def test_live_chat_guard_same_second_tie_breakers_and_after_ts_conservative(self) -> None:
        now = int(time.time())
        p2p_chat = "p2p_tie_chat"
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "messages.db"
            ai_sent_path = Path(td) / "ai_sent_msg_ids.txt"
            con = _make_messages_db(db_path)
            env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
            env_cfg.db_path = db_path
            try:
                _insert_msg(
                    con,
                    msg_id="7000000000000000501",
                    chat_id=p2p_chat,
                    chat_type=1,
                    sender_id="u_owner",
                    sender_name="Owner",
                    direction="out",
                    create_time=now,
                    content="同秒主人发言",
                )
                with mock.patch.object(larkx_watch, "AI_SENT_IDS_FILE", ai_sent_path):
                    # Only after_ts supplied & owner_ts == after_ts -> conservatively block
                    g_same = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=p2p_chat,
                        quote_id=None,
                        effective_root_id=None,
                        reply_in_thread=False,
                        live_guard_secs=180,
                        only_block_after_message=True,
                        after_ts=now,
                    )
                    self.assertIsNotNone(g_same)
                    # Exact same msg_id -> never falsely blocks itself
                    g_self = larkx_watch._check_owner_live_chat_guard(
                        env_cfg,
                        chat_id=p2p_chat,
                        quote_id=None,
                        effective_root_id=None,
                        reply_in_thread=False,
                        live_guard_secs=180,
                        reply_to_msg_id="7000000000000000501",
                        only_block_after_message=True,
                        after_ts=now,
                    )
                    self.assertIsNone(g_self)
            finally:
                con.close()

    # ------------------------------------------------------------------
    # 2c. Important fix: reaction / explicit --after-ts not overridden by old reply-to
    # ------------------------------------------------------------------
    def test_live_chat_guard_reaction_explicit_after_ts_not_overridden_by_old_reply_to(self) -> None:
        base = int(time.time()) - 50
        t_old = base          # t=100: older message
        t_owner_1 = base + 10 # t=110: owner spoke before reaction
        t_react = base + 20   # t=120: colleague reacted to older message
        t_owner_2 = base + 25 # t=125: owner spoke AFTER reaction

        p2p_chat = "p2p_react_after_ts"
        grp_chat = "grp_react_after_ts"
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "messages.db"
            ai_sent_path = td_path / "ai_sent_msg_ids.txt"
            con = _make_messages_db(db_path)
            env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
            env_cfg.db_path = db_path
            env_cfg.my_user_id.return_value = "u_owner"
            try:
                old_row_id = _insert_msg(
                    con,
                    msg_id="m_old_100",
                    chat_id=p2p_chat,
                    chat_name="Bob",
                    chat_type=1,
                    sender_id="u_owner",
                    sender_name="Owner",
                    direction="out",
                    create_time=t_old,
                    content="旧消息内容",
                )
                _insert_msg(
                    con,
                    msg_id="m_owner_110",
                    chat_id=p2p_chat,
                    chat_name="Bob",
                    chat_type=1,
                    sender_id="u_owner",
                    sender_name="Owner",
                    direction="out",
                    create_time=t_owner_1,
                    content="主人 110s 发过一句",
                )
                # Group topic mirror for bot reply path verification
                _insert_msg(
                    con,
                    msg_id="g_old_100",
                    chat_id=grp_chat,
                    chat_name="Group",
                    chat_type=2,
                    scope="topic",
                    position=-3,
                    root_id="g_old_100",
                    sender_id="u_bob",
                    sender_name="Bob",
                    direction="in",
                    create_time=t_old,
                    content="群旧消息",
                )
                _insert_msg(
                    con,
                    msg_id="g_owner_110",
                    chat_id=grp_chat,
                    chat_name="Group",
                    chat_type=2,
                    scope="topic",
                    position=-3,
                    root_id="g_old_100",
                    sender_id="u_owner",
                    sender_name="Owner",
                    direction="out",
                    create_time=t_owner_1,
                    content="主人 110s 话题发言",
                )

                react_ev = {
                    "event_kind": "reaction",
                    "id": 0,
                    "reaction_id": 1,
                    "msg_id": "m_old_100",
                    "target_msg_row_id": old_row_id,
                    "chat_id": p2p_chat,
                    "chat_name": "Bob",
                    "chat_type": "P2P",
                    "direction": "in",
                    "reaction": {"action_time": t_react, "emoji_type": "DONE"},
                    "gate": {"category": "p2p_reaction_signal"},
                }
                bot_target = {
                    "oc_chat_id": "oc_grp_test",
                    "bot_name": "AvatarBot",
                    "reason": "explicit_as_bot",
                    "reply_in_thread": True,
                    "target_numeric_id": "g_old_100",
                }
                bot_resolved = {"root": "g_old_100", "quote": None, "chat_name": "Group", "chat_type": 2}
                bot_cfg = {"permissions": {"live_chat_guard": {"enabled": True, "window_secs": 180, "only_block_after_message": True}}}

                with mock.patch.object(larkx_watch, "AI_SENT_IDS_FILE", ai_sent_path):
                    # 1. Before t=125: owner only spoke at t=110 (< t_react=120) -> MUST ALLOW across router, user send, and bot reply!
                    r_ok = router_state.check_event_live_chat_guard(
                        env_cfg, react_ev, live_guard_secs=180, only_block_after_message=True
                    )
                    self.assertFalse(r_ok["blocked"])

                    send_args_dry = argparse.Namespace(
                        chat_id=p2p_chat,
                        oc_chat_id=None,
                        backend="larkx",
                        format="plain",
                        title=None,
                        root=None,
                        quote="m_old_100",
                        at=None,
                        no_auto_at=False,
                        live_guard_secs=180,
                        guard_reply_to="m_old_100",
                        guard_after_ts=float(t_react),
                        guard_any_recent=False,
                        force_after_owner=False,
                        idempotency_key=None,
                        text="收到表情，马上跟进",
                        text_file=None,
                        text_stdin=False,
                        execute=False,
                    )
                    buf_u1 = io.StringIO()
                    with redirect_stdout(buf_u1):
                        rc_u1 = larkx_watch.cmd_send(env_cfg, send_args_dry)
                    self.assertEqual(rc_u1, 0)
                    self.assertEqual(json.loads(buf_u1.getvalue())["live_chat_guard"], {"blocked": False})

                    bot_args = argparse.Namespace(
                        chat_id=grp_chat,
                        reply_to="g_old_100",
                        root="g_old_100",
                        quote=None,
                        as_identity="bot",
                        title=None,
                        format="plain",
                        force_after_owner=False,
                        live_guard_secs=180,
                        after_ts=float(t_react),
                        source_thread="t1",
                        summary="",
                        kind="direct_reply",
                        no_log=True,
                        execute=False,
                    )
                    buf_b1 = io.StringIO()
                    with (
                        mock.patch.object(feishu_reply, "_resolve_om_message_id", return_value="om_old_100"),
                        redirect_stdout(buf_b1),
                    ):
                        rc_b1 = feishu_reply._send_group_bot_reply(
                            bot_target, "ok", None, bot_args, bot_cfg, env_cfg, bot_resolved, om_cache_path=td_path / "om.json"
                        )
                    self.assertEqual(rc_b1, 0)
                    self.assertEqual(json.loads(buf_b1.getvalue())["live_chat_guard"], {"blocked": False})

                    # Verify feishu_reply._build_send_cmd preserves float --guard-after-ts
                    built = feishu_reply._build_send_cmd(
                        chat_id=p2p_chat,
                        root=None,
                        quote="m_old_100",
                        at_list=[],
                        fmt="plain",
                        title=None,
                        force_after_owner=False,
                        live_guard_secs=180,
                        execute=True,
                        no_auto_at=False,
                        guard_reply_to="m_old_100",
                        only_block_after_message=True,
                        guard_after_ts=t_react + 0.25,
                    )
                    self.assertIn("--guard-after-ts", built)
                    self.assertIn(str(t_react + 0.25), built)

                    # 2. Now owner speaks at t=125 (> t_react=120) -> MUST BLOCK in router, user send (rc=2), and bot reply (rc=2)!
                    _insert_msg(
                        con,
                        msg_id="m_owner_125",
                        chat_id=p2p_chat,
                        chat_name="Bob",
                        chat_type=1,
                        sender_id="u_owner",
                        sender_name="Owner",
                        direction="out",
                        create_time=t_owner_2,
                        content="主人 125s 亲自回复了",
                    )
                    _insert_msg(
                        con,
                        msg_id="g_owner_125",
                        chat_id=grp_chat,
                        chat_name="Group",
                        chat_type=2,
                        scope="topic",
                        position=-3,
                        root_id="g_old_100",
                        sender_id="u_owner",
                        sender_name="Owner",
                        direction="out",
                        create_time=t_owner_2,
                        content="主人 125s 话题接管",
                    )

                    r_blk = router_state.check_event_live_chat_guard(
                        env_cfg, react_ev, live_guard_secs=180, only_block_after_message=True
                    )
                    self.assertTrue(r_blk["blocked"])

                    send_args_exec = argparse.Namespace(**{**vars(send_args_dry), "execute": True})
                    buf_u2 = io.StringIO()
                    with redirect_stdout(buf_u2):
                        rc_u2 = larkx_watch.cmd_send(env_cfg, send_args_exec)
                    self.assertEqual(rc_u2, 2)
                    self.assertEqual(json.loads(buf_u2.getvalue())["aborted"], "live_chat_guard")

                    bot_args_exec = argparse.Namespace(**{**vars(bot_args), "execute": True})
                    buf_b2 = io.StringIO()
                    with (
                        mock.patch.object(feishu_reply, "_resolve_om_message_id", return_value="om_old_100"),
                        redirect_stdout(buf_b2),
                    ):
                        rc_b2 = feishu_reply._send_group_bot_reply(
                            bot_target, "ok", None, bot_args_exec, bot_cfg, env_cfg, bot_resolved, om_cache_path=td_path / "om.json"
                        )
                    self.assertEqual(rc_b2, 2)
                    self.assertEqual(json.loads(buf_b2.getvalue())["aborted"], "live_chat_guard")
            finally:
                con.close()

    # ------------------------------------------------------------------
    # 2d. Important fix: incremental log-offset AUTH_EXPIRED detection (no health file)
    # ------------------------------------------------------------------
    def test_upstream_larkx_log_offset_ignores_old_auth_expired_catches_new_unprefixed_line(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            log_path = td_path / "listen.log"
            health_path = td_path / "listener_health.json"  # intentionally absent
            wh_path = td_path / "webhook.json"
            queue_path = td_path / "inbox-queue.jsonl"
            wh_path.write_text(json.dumps({"webhook_url": "http://127.0.0.1:9/hook", "secret": "s"}), encoding="utf-8")

            # Pre-existing historical log entry containing AUTH_EXPIRED (must NOT trigger false alert!)
            log_path.write_text(
                "Traceback (most recent call last):\n"
                "larkx.auth.AuthExpired: old historical session expired\n"
                "2026-12-09 00:00:01 | INFO | WS 已连接\n",
                encoding="utf-8",
            )

            cfg = mock.Mock(spec=larkx_watch.EnvConfig)
            cfg.pid_path = td_path / "listener.pid"
            cfg.health_path = health_path
            cfg.log_path = log_path
            hs: dict = {}

            # 1. First observation records startup byte offset -> historical AuthExpired is ignored
            with (
                mock.patch.object(larkx_watch, "find_listener_procs", return_value=[{"pid": 555, "has_agent": False}]),
                mock.patch("subprocess.run") as run_mock,
            ):
                alert_ts, restarted = feishu_inbox_daemon._ensure_receive_only_listener(
                    0.0, wh_path, cfg=cfg, gate_cfg={}, health_state=hs, queue_file=queue_path
                )
            self.assertFalse(restarted)
            self.assertEqual(alert_ts, 0.0)
            run_mock.assert_not_called()
            self.assertEqual(hs["log_offset"], log_path.stat().st_size)

            # 2. Append a brand-new timestamp-less traceback line: `AuthExpired: ...`
            with open(log_path, "a", encoding="utf-8") as f:
                f.write("Traceback (most recent call last):\nAuthExpired: websocket token revoked\n")

            delivered_alerts: list[dict] = []

            def fake_subproc(cmd, **kwargs):
                if "stop-listener" in cmd:
                    return mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
                return mock.Mock(returncode=1, stdout='{"ok": false, "status": "AUTH_EXPIRED"}', stderr="")

            with (
                mock.patch.object(larkx_watch, "find_listener_procs", return_value=[{"pid": 555, "has_agent": False}]),
                mock.patch("subprocess.run", side_effect=fake_subproc),
                mock.patch.object(
                    feishu_inbox_daemon,
                    "_post_webhook",
                    side_effect=lambda _cfg, payload: (delivered_alerts.append(payload) or True, 200, "ok"),
                ),
            ):
                alert_ts2, restarted2 = feishu_inbox_daemon._ensure_receive_only_listener(
                    0.0, wh_path, cfg=cfg, gate_cfg={}, health_state=hs, queue_file=queue_path
                )
            self.assertFalse(restarted2)
            self.assertGreater(alert_ts2, 0.0)
            self.assertEqual(len(delivered_alerts), 1)
            self.assertEqual(delivered_alerts[0]["system_alert"], "LARKX_AUTH_EXPIRED")

            # 3. Log rotation / truncation resets offset to 0 and detects newly written unprefixed AuthExpired
            log_path.write_text("AuthExpired: rotated log error\n", encoding="utf-8")
            res_rot = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 555, "has_agent": False}],
                health_path,
                log_path,
                time.time(),
                listener_seen_since_ts=time.time() - 600,
                health_file_seen=False,
                log_start_offset=999999,
            )
            self.assertFalse(res_rot["healthy"])
            self.assertEqual(res_rot["action"], "restart")
            self.assertEqual(res_rot["reason"], "auth_expired_in_log")

    def test_auth_expired_in_log_alerts_even_when_ensure_listener_returns_zero_and_respects_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            log_path = td_path / "listen.log"
            health_path = td_path / "listener_health.json"
            wh_path = td_path / "webhook.json"
            queue_path = td_path / "inbox-queue.jsonl"
            wh_path.write_text(json.dumps({"webhook_url": "http://127.0.0.1:9/hook", "secret": "s"}), encoding="utf-8")
            log_path.write_text("2026-12-09 00:00:01 | INFO | WS 已连接\n", encoding="utf-8")

            cfg = mock.Mock(spec=larkx_watch.EnvConfig)
            cfg.pid_path = td_path / "listener.pid"
            cfg.health_path = health_path
            cfg.log_path = log_path
            hs: dict = {
                "last_pids": (555,),
                "seen_since_ts": time.time() - 600,
                "log_offset": log_path.stat().st_size,
            }

            # Append a new unprefixed AuthExpired line
            with open(log_path, "a", encoding="utf-8") as f:
                f.write("AuthExpired: session expired while listener restarted\n")

            delivered_alerts: list[dict] = []

            def fake_subproc_rc0(cmd, **kwargs):
                if "stop-listener" in cmd:
                    return mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
                return mock.Mock(returncode=0, stdout='{"ok": true, "status": "STARTED", "pid": 556}', stderr="")

            with (
                mock.patch.object(
                    larkx_watch,
                    "find_listener_procs",
                    side_effect=[
                        [{"pid": 555, "has_agent": False}],
                        [{"pid": 556, "has_agent": False}],
                    ],
                ),
                mock.patch("subprocess.run", side_effect=fake_subproc_rc0),
                mock.patch.object(
                    feishu_inbox_daemon,
                    "_post_webhook",
                    side_effect=lambda _cfg, payload: (delivered_alerts.append(payload) or True, 200, "ok"),
                ),
            ):
                alert_ts, restarted = feishu_inbox_daemon._ensure_receive_only_listener(
                    0.0,
                    wh_path,
                    cfg=cfg,
                    gate_cfg={"listener": {"health_check": {"restart_cooldown_secs": 0}}},
                    health_state=hs,
                    queue_file=queue_path,
                )

            self.assertTrue(restarted)
            self.assertGreater(alert_ts, 0.0)
            self.assertEqual(len(delivered_alerts), 1)
            self.assertEqual(delivered_alerts[0]["system_alert"], "LARKX_AUTH_EXPIRED")

            # Another AuthExpired within 1800s alert cooldown -> restarts but MUST NOT send duplicate alert
            with open(log_path, "a", encoding="utf-8") as f:
                f.write("AuthExpired: repeated within cooldown\n")
            hs["last_restart_ts"] = 0.0  # bypass restart cooldown so we specifically exercise alert cooldown

            with (
                mock.patch.object(
                    larkx_watch,
                    "find_listener_procs",
                    side_effect=[
                        [{"pid": 556, "has_agent": False}],
                        [{"pid": 557, "has_agent": False}],
                    ],
                ),
                mock.patch("subprocess.run", side_effect=fake_subproc_rc0),
                mock.patch.object(
                    feishu_inbox_daemon,
                    "_post_webhook",
                    side_effect=lambda _cfg, payload: (delivered_alerts.append(payload) or True, 200, "ok"),
                ),
            ):
                alert_ts2, restarted2 = feishu_inbox_daemon._ensure_receive_only_listener(
                    alert_ts,
                    wh_path,
                    cfg=cfg,
                    gate_cfg={"listener": {"health_check": {"restart_cooldown_secs": 0}}},
                    health_state=hs,
                    queue_file=queue_path,
                )

            self.assertTrue(restarted2)
            self.assertEqual(alert_ts2, alert_ts)
            self.assertEqual(len(delivered_alerts), 1)

    def test_feishu_reply_502_fallback_preserves_float_guard_after_ts(self) -> None:
        base = int(time.time()) - 30
        after_ts_float = float(base) + 12.345
        grp_chat = "grp_502_fallback"
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "messages.db"
            cfg_path = td_path / "config.json"
            con = _make_messages_db(db_path)
            try:
                _insert_msg(
                    con,
                    msg_id="g_502_root",
                    chat_id=grp_chat,
                    chat_name="Dev Group",
                    chat_type=2,
                    scope="chat",
                    position=50,
                    sender_id="u_bob",
                    sender_name="Bob",
                    direction="in",
                    create_time=base,
                    content="主群提问触发话题回复",
                )
            finally:
                con.close()

            cfg_data = {
                "permissions": {
                    "live_chat_guard": {
                        "enabled": True,
                        "window_secs": 180,
                        "only_block_after_message": True,
                    },
                    "reply_threading_policy": {
                        "force_topic_chat_ids": [grp_chat],
                    },
                },
                "pmo_collaboration": {
                    "dispatch_log_file": str(td_path / "dispatch.jsonl"),
                },
            }
            cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")

            env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
            env_cfg.db_path = db_path
            env_cfg.my_user_id.return_value = "u_owner"

            called_cmds: list[list[str]] = []

            def fake_subproc_run(cmd, **kwargs):
                called_cmds.append(list(cmd))
                if len(called_cmds) == 1:
                    return mock.Mock(returncode=1, stdout="", stderr="HTTP 502 Bad Gateway")
                return mock.Mock(returncode=0, stdout='{"ok": true, "msg_id": "m_sent_fb"}\n', stderr="")

            argv = [
                "feishu_reply.py",
                "--chat-id",
                grp_chat,
                "--reply-to",
                "g_502_root",
                "--as",
                "user",
                "--after-ts",
                str(after_ts_float),
                "--text",
                "排查结论已同步",
                "--config",
                str(cfg_path),
                "--no-log",
                "--execute",
            ]
            buf = io.StringIO()
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(feishu_reply.larkx_watch, "EnvConfig", return_value=env_cfg),
                mock.patch("subprocess.run", side_effect=fake_subproc_run),
                redirect_stdout(buf),
            ):
                rc = feishu_reply.main()

            self.assertEqual(rc, 0)
            self.assertEqual(len(called_cmds), 2)
            # First call used topic --root and failed with 502
            self.assertIn("--root", called_cmds[0])
            self.assertIn("--guard-after-ts", called_cmds[0])
            self.assertEqual(
                called_cmds[0][called_cmds[0].index("--guard-after-ts") + 1],
                str(after_ts_float),
            )
            # Second call is the 502 fallback (no --root, pure --quote) and MUST preserve exact float --guard-after-ts
            self.assertNotIn("--root", called_cmds[1])
            self.assertIn("--quote", called_cmds[1])
            self.assertIn("--guard-after-ts", called_cmds[1])
            self.assertEqual(
                called_cmds[1][called_cmds[1].index("--guard-after-ts") + 1],
                str(after_ts_float),
            )

    # ------------------------------------------------------------------
    # 3. Windows STARTUPINFO/SW_HIDE + pythonw.exe + wait-secs + Admin warning
    # ------------------------------------------------------------------
    def test_windows_subprocess_hidden_kwargs_startupinfo_sw_hide_no_detached(self) -> None:
        class FakeStartupInfo:
            def __init__(self) -> None:
                self.dwFlags = 0
                self.wShowWindow = 1

        win_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        win_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        win_detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        win_use_show = 0x00000001
        win_sw_hide = 0

        with (
            mock.patch.object(platform_compat, "IS_WINDOWS", True),
            mock.patch.object(subprocess, "STARTUPINFO", FakeStartupInfo, create=True),
            mock.patch.object(subprocess, "STARTF_USESHOWWINDOW", win_use_show, create=True),
            mock.patch.object(subprocess, "SW_HIDE", win_sw_hide, create=True),
        ):
            kw_short = platform_compat.subprocess_hidden_kwargs(detached=False)
            self.assertEqual(kw_short["creationflags"], win_no_window)
            self.assertEqual(kw_short["creationflags"] & win_detached, 0)
            self.assertIn("startupinfo", kw_short)
            self.assertTrue(kw_short["startupinfo"].dwFlags & win_use_show)
            self.assertEqual(kw_short["startupinfo"].wShowWindow, win_sw_hide)

            kw_det = platform_compat.subprocess_hidden_kwargs(detached=True)
            self.assertEqual(kw_det["creationflags"], win_no_window | win_new_group)
            self.assertEqual(kw_det["creationflags"] & win_detached, 0)
            self.assertIn("startupinfo", kw_det)
            self.assertTrue(kw_det["startupinfo"].dwFlags & win_use_show)
            self.assertEqual(kw_det["startupinfo"].wShowWindow, win_sw_hide)

    def test_windows_ensure_listener_prefers_pythonw_and_default_wait_secs_25(self) -> None:
        parser = larkx_watch.build_parser()
        parsed = parser.parse_args(["ensure-listener"])
        self.assertEqual(parsed.wait_secs, 25.0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lx_dir = root / "LarkAgentX"
            scripts_dir = lx_dir / ".venv" / "Scripts"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            py_exe = scripts_dir / "python.exe"
            pyw_exe = scripts_dir / "pythonw.exe"
            py_exe.write_text("", encoding="utf-8")
            pyw_exe.write_text("", encoding="utf-8")

            cfg = mock.Mock(spec=larkx_watch.EnvConfig)
            cfg.larkx_dir = lx_dir
            cfg.data_dir = lx_dir / "data"
            cfg.log_path = cfg.data_dir / "listen.log"
            cfg.pid_path = cfg.data_dir / "listener.pid"
            cfg.venv_python = py_exe

            captured_cmd: list[str] = []

            def fake_popen(cmd, **kwargs):
                captured_cmd.extend(cmd)
                # Write WS connected marker into listen.log so ensure-listener succeeds cleanly
                cfg.log_path.write_text("2026-12-09 00:00:01 | INFO | WS 已连接\n", encoding="utf-8")
                p = mock.Mock()
                p.pid = 7788
                p.poll.return_value = None
                return p

            buf = io.StringIO()
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch.object(larkx_watch, "find_listener_procs", return_value=[]),
                mock.patch.object(larkx_watch, "run_larkx_py", return_value=(0, '{"ok": true, "message": "ok"}\n', "")),
                mock.patch("subprocess.Popen", side_effect=fake_popen),
                redirect_stdout(buf),
            ):
                rc = larkx_watch.cmd_ensure_listener(cfg, argparse.Namespace(wait_secs=5.0))

            self.assertEqual(rc, 0)
            self.assertEqual(captured_cmd[0], str(pyw_exe))
            self.assertEqual(captured_cmd[1:], ["-m", "larkx.cli", "listen"])
            pid_meta = json.loads(cfg.pid_path.read_text(encoding="utf-8"))
            self.assertEqual(pid_meta["exe"], str(pyw_exe))

    def test_windows_admin_warnings_in_doctor_and_powershell_scripts(self) -> None:
        install_ps1 = (REPO_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
        task_ps1 = (REPO_ROOT / "deploy" / "register-windows-task.ps1").read_text(encoding="utf-8")
        self.assertIn("Test-IsAdministrator", install_ps1)
        self.assertIn("Administrator", install_ps1)
        self.assertNotIn("Write-Error", install_ps1)
        self.assertIn("Test-IsAdministrator", task_ps1)
        self.assertIn("Administrator", task_ps1)
        self.assertNotIn("Write-Error", task_ps1)

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = state_dir / "config.json"
            env_path = state_dir / ".env"
            cfg_path.write_text(json.dumps({"listener": {}}), encoding="utf-8")
            env_path.write_text("", encoding="utf-8")

            buf = io.StringIO()
            with (
                mock.patch.object(platform_compat, "IS_WINDOWS", True),
                mock.patch.object(platform_compat, "is_windows_admin", return_value=True),
                redirect_stdout(buf),
            ):
                rc = setup_mod.run_doctor(state_dir, cfg_path, env_path)

            self.assertEqual(rc, 0)  # warn_only=True must not fail doctor
            out = buf.getvalue()
            self.assertIn("[WARN] Windows privilege level", out)
            self.assertIn("Administrator", out)

    # ------------------------------------------------------------------
    # 4. System notification bots + detect_larkx_capabilities + legacy automations
    # ------------------------------------------------------------------
    def test_decision_gate_ignores_pin_and_custom_system_senders(self) -> None:
        now = int(time.time())
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_path = td_path / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "decision_gate": {
                            "log_file": str(td_path / "gate.log"),
                            "ignored_senders": ["告警机器人X"],
                            "system_bot_names": ["发布播报号"],
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            db_path = td_path / "missing.db"

            for sender, chat_name in (
                ("Pin了", "Pin了"),
                ("飞书安全", "飞书安全"),
                ("告警机器人X", "运维告警"),
                ("发布播报号", "发版通知"),
            ):
                row = {
                    "id": 1,
                    "msg_id": f"sys_{sender}",
                    "chat_id": "c_sys",
                    "chat_name": chat_name,
                    "chat_type": 1,
                    "sender_id": "u_sys",
                    "sender_name": sender,
                    "msg_type_name": "TEXT",
                    "content": "你有一条新通知",
                    "create_time": now,
                }
                dec = decision_gate.evaluate_row(row, db_path, config_path=cfg_path)
                self.assertEqual(dec["action"], "IGNORE", f"{sender} should be ignored")
                self.assertEqual(dec["layer"], "rule")
                self.assertEqual(dec["category"], "system_noise")

    def test_detect_larkx_capabilities_distinguishes_standard_vs_enhanced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Standard upstream larkx 2.1.0 (in venv site-packages)
            std_dir = root / "larkx_standard"
            std_pkg = std_dir / ".venv" / "Lib" / "site-packages" / "larkx"
            std_pkg.mkdir(parents=True, exist_ok=True)
            (std_pkg / "client.py").write_text(
                "class LarkClient:\n    def send_msg(self, text, cid): pass\n",
                encoding="utf-8",
            )
            (std_pkg / "storage.py").write_text(
                "class Storage:\n    def save_message(self, m): pass\n",
                encoding="utf-8",
            )
            (std_pkg / "cli.py").write_text(
                "def listen(): pass\n",
                encoding="utf-8",
            )

            caps_std = setup_mod.detect_larkx_capabilities(std_dir)
            self.assertTrue(caps_std["found"])
            self.assertEqual(caps_std["tier"], "standard")
            self.assertFalse(caps_std["listener_health"])
            self.assertFalse(caps_std["incremental_backfill"])
            self.assertFalse(caps_std["reaction_watch_fallback"])

            # 2. Enhanced custom LarkAgentX checkout
            enh_dir = root / "larkx_enhanced"
            enh_pkg = enh_dir / "larkx"
            enh_pkg.mkdir(parents=True, exist_ok=True)
            (enh_pkg / "client.py").write_text(
                "class LarkClient:\n"
                "    def pull_active_feed(self, count=40): pass\n"
                "    def get_chats_info(self, ids): pass\n"
                "    def pull_reactions(self, ids): pass\n"
                "    def pull_messages_by_ids(self, ids): pass\n",
                encoding="utf-8",
            )
            (enh_pkg / "storage.py").write_text(
                "class Storage:\n    def save_reaction(self, rev): pass\n",
                encoding="utf-8",
            )
            (enh_pkg / "cli.py").write_text(
                "HEALTH_FILE = 'listener_health.json'\n",
                encoding="utf-8",
            )

            caps_enh = setup_mod.detect_larkx_capabilities(enh_dir)
            self.assertTrue(caps_enh["found"])
            self.assertEqual(caps_enh["tier"], "enhanced")
            self.assertTrue(caps_enh["listener_health"])
            self.assertTrue(caps_enh["incremental_backfill"])
            self.assertTrue(caps_enh["reaction_watch_fallback"])
            self.assertTrue(caps_enh["refetch_by_ids"])

            # 3. Missing directory
            caps_missing = setup_mod.detect_larkx_capabilities(root / "nonexistent")
            self.assertFalse(caps_missing["found"])
            self.assertEqual(caps_missing["tier"], "unknown")

            # 4. Wizard auto-sets config toggles based on detected tier
            state_std = root / "state_std"
            buf1 = io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "setup.py",
                        "--state-dir",
                        str(state_std),
                        "--non-interactive",
                        "--owner-name",
                        "StdUser",
                        "--larkx-dir",
                        str(std_dir),
                    ],
                ),
                redirect_stdout(buf1),
            ):
                self.assertEqual(setup_mod.main(), 0)
            cfg_std = json.loads((state_std / "config.json").read_text(encoding="utf-8"))
            self.assertFalse(cfg_std["listener"]["incremental_backfill"]["enabled"])
            self.assertFalse(cfg_std["reaction_watch"]["fallback_poll"]["enabled"])

            state_enh = root / "state_enh"
            buf2 = io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "setup.py",
                        "--state-dir",
                        str(state_enh),
                        "--non-interactive",
                        "--owner-name",
                        "EnhUser",
                        "--larkx-dir",
                        str(enh_dir),
                    ],
                ),
                redirect_stdout(buf2),
            ):
                self.assertEqual(setup_mod.main(), 0)
            cfg_enh = json.loads((state_enh / "config.json").read_text(encoding="utf-8"))
            self.assertTrue(cfg_enh["listener"]["incremental_backfill"]["enabled"])
            self.assertTrue(cfg_enh["reaction_watch"]["fallback_poll"]["enabled"])

    def test_detect_conflicting_automations_non_blocking_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            auto_dir = fake_home / ".codex" / "automations"
            (auto_dir / "feishu-active").mkdir(parents=True, exist_ok=True)
            (auto_dir / "long-paused").mkdir(parents=True, exist_ok=True)
            (auto_dir / "unknown-status").mkdir(parents=True, exist_ok=True)
            (auto_dir / "unrelated-notes").mkdir(parents=True, exist_ok=True)

            # 1. Active Feishu automation.toml -> reported with status="active"
            active_feishu = auto_dir / "feishu-active" / "automation.toml"
            active_feishu.write_text(
                'name = "Feishu Polling"\nstatus = "ACTIVE"\nprompt = "Check lark messages"\n',
                encoding="utf-8",
            )

            # 2. Long >40 KiB automation.toml whose trailing status = "PAUSED" appears past 40 KiB -> NOT reported
            long_paused = auto_dir / "long-paused" / "automation.toml"
            padding = ("# filler line for long prompt body\n" * 1300)  # > 44 KiB
            self.assertGreater(len(padding.encode("utf-8")), 40 * 1024)
            long_paused.write_text(
                'name = "Legacy Feishu Watch"\n'
                'prompt = """\n'
                f"{padding}"
                'Check feishu inbox\n'
                '"""\n'
                'status = "PAUSED"\n',
                encoding="utf-8",
            )

            # 3. Missing status field -> reported with status="unknown"
            unknown_feishu = auto_dir / "unknown-status" / "automation.toml"
            unknown_feishu.write_text(
                'name = "Lark Sync"\ncommand = "python lark_poll.py"\n',
                encoding="utf-8",
            )

            # 4. Unrelated automation.toml -> NOT reported
            unrelated = auto_dir / "unrelated-notes" / "automation.toml"
            unrelated.write_text('name = "Daily Notes"\nstatus = "ACTIVE"\n', encoding="utf-8")

            # 5. Sibling secrets.toml containing lark keywords -> MUST NEVER be opened or read!
            secrets_toml = auto_dir / "secrets.toml"
            secrets_toml.write_text('lark_api_secret = "do-not-open"\n', encoding="utf-8")
            nested_secrets = auto_dir / "feishu-active" / "secrets.toml"
            nested_secrets.write_text('feishu_token = "do-not-open-either"\n', encoding="utf-8")

            opened_paths: list[str] = []
            real_open = open

            def tracking_open(file, *args, **kwargs):
                opened_paths.append(str(file))
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=tracking_open):
                found = setup_mod.detect_conflicting_automations(home_dir=fake_home)

            # secrets.toml MUST NEVER have been opened
            self.assertFalse(any(p.endswith("secrets.toml") for p in opened_paths), opened_paths)

            by_path = {entry["path"]: entry for entry in found}
            self.assertEqual(set(by_path.keys()), {active_feishu, unknown_feishu})
            self.assertEqual(by_path[active_feishu]["status"], "active")
            self.assertEqual(by_path[unknown_feishu]["status"], "unknown")
            self.assertNotIn(long_paused, by_path)

            # Verify --doctor emits WARN with status labels without failing exit code
            state_dir = fake_home / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = state_dir / "config.json"
            env_path = state_dir / ".env"
            cfg_path.write_text(json.dumps({"listener": {}}), encoding="utf-8")
            env_path.write_text("", encoding="utf-8")

            buf = io.StringIO()
            with (
                mock.patch.object(setup_mod, "detect_conflicting_automations", return_value=found),
                redirect_stdout(buf),
            ):
                rc = setup_mod.run_doctor(state_dir, cfg_path, env_path)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("[WARN] Conflicting legacy polling automations", out)
            self.assertIn("feishu-active/automation.toml(status=active)", out)
            self.assertIn("unknown-status/automation.toml(status=unknown)", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
