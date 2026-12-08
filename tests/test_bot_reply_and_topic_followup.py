#!/usr/bin/env python3
"""Comprehensive unit tests for:
1. Requirement A: Group `@AssistantBot` & bot-replied topics auto-replying as bot「AssistantBot」via `lark-cli --as bot`
   (including `--reply-in-thread`, card/markdown/plain modes, fallback, `--as user`/`--as bot` overrides,
   and strict exclusion of dedicated `bot_group_routes` like Model Gateway Group).
2. Requirement B: Continuous listening for non-`@` follow-ups (both colleagues and owner) inside
   AI-replied, bot-replied, and auto-bound topics without needing to re-`@`.
3. Anti-loop guarantees (bot self-echo, AI personal-account `sender='我'` & WS-echo `ai_sent_msg_ids.txt`).
4. Smart `live_chat_guard` in multi-turn AI/bot topics (blocks real live human takeover while never
   falsely killing follow-ups after AI/bot replies or owner's own follow-ups).
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_gate  # noqa: E402
import feishu_inbox_daemon  # noqa: E402
import feishu_reply  # noqa: E402
import larkx_watch  # noqa: E402
import router_state  # noqa: E402


SCHEMA_SQL = """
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


def _make_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.executescript(SCHEMA_SQL)
    con.commit()
    return con


def _insert_msg(
    con: sqlite3.Connection,
    *,
    msg_id: str,
    chat_id: str = "1000000000000000020",
    chat_name: str = "Product Feedback Group",
    chat_type: int = 2,
    scope: str = "chat",
    position: int = 100,
    root_id: str = "",
    parent_id: str = "",
    anchor: str = "",
    sender_id: str = "10001",
    sender_name: str = "Alice",
    direction: str = "in",
    msg_type: int = 4,
    msg_type_name: str = "TEXT",
    create_time: int | None = None,
    content: str = "",
) -> int:
    ct = int(create_time if create_time is not None else time.time())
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
            ct,
            content,
        ),
    )
    con.commit()
    return int(cur.lastrowid)


class TestBotReplyAndTopicFollowup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db_path = self.tmp_dir / "messages.db"
        self.con = _make_db(self.db_path)
        self.bindings_path = self.tmp_dir / "auto-bindings.json"
        self.ai_sent_path = self.tmp_dir / "ai_sent_msg_ids.txt"
        self.om_cache_path = self.tmp_dir / "om-id-cache.json"
        self.bot_chats_cache_path = self.tmp_dir / "bot-chats-cache.json"
        self.cfg_path = self.tmp_dir / "feishu-inbox-config.json"

        self.owner_uid = "1000000000000000001"
        self.bot_uid = "1000000000000000002"
        self.group_id = "1000000000000000020"
        self.group_oc = "oc_test_group_product_001"
        self.relay_group_id = "1000000000000000021"
        self.relay_group_oc = "oc_test_group_gateway_002"
        self.no_bot_group_id = "1000000000000009999"

        self.cfg_data = {
            "listener": {"mention_names": ["Owner"]},
            "decision_gate": {
                "log_file": str(self.tmp_dir / "gate.log"),
                "ai_topic_followup_ttl_secs": 604800,
            },
            "owner_bot_dm": {
                "chat_ids": ["1000000000000000010"],
                "owner_open_id": "ou_test_owner_001",
                "bot_name": "AssistantBot",
            },
            "bot_identity": {
                "bot_name": "AssistantBot",
                "bot_app_id": "cli_test_app_001",
                "bot_open_id": "ou_test_bot_001",
                "bot_numeric_id": self.bot_uid,
                "mention_names": ["AssistantBot"],
                "auto_reply_as_bot_on_mention": True,
                "auto_reply_as_bot_in_bot_topics": True,
                "group_oc_chat_ids": {
                    self.group_id: self.group_oc,
                    self.relay_group_id: self.relay_group_oc,
                },
            },
            "auto_shard_pool": {
                "auto_bindings_file": str(self.bindings_path),
            },
            "permissions": {
                "reply_threading_policy": {
                    "force_topic_chat_ids": [self.group_id],
                },
                "topic_thread_bindings": {},
            },
            "bot_group_routes": [
                {
                    "name": "dedicated_bot_lane",
                    "enabled": True,
                    "chat_id": self.relay_group_id,
                    "oc_chat_id": self.relay_group_oc,
                    "bot_name": "AssistantBot",
                    "bot_numeric_id": self.bot_uid,
                }
            ],
            "pmo_collaboration": {
                "dispatch_log_file": str(self.tmp_dir / "dispatch.jsonl"),
            },
        }
        self.cfg_path.write_text(json.dumps(self.cfg_data, ensure_ascii=False), encoding="utf-8")

        self.env_cfg = mock.MagicMock(spec=larkx_watch.EnvConfig)
        self.env_cfg.db_path = self.db_path
        self.env_cfg.my_user_id.return_value = self.owner_uid

        self._orig_ai_sent = larkx_watch.AI_SENT_IDS_FILE
        self._orig_dg_ai_sent = decision_gate.DEFAULT_AI_SENT_IDS_FILE
        self._orig_dg_bindings = decision_gate.DEFAULT_BINDINGS_FILE
        larkx_watch.AI_SENT_IDS_FILE = self.ai_sent_path
        decision_gate.DEFAULT_AI_SENT_IDS_FILE = self.ai_sent_path
        decision_gate.DEFAULT_BINDINGS_FILE = self.bindings_path

    def tearDown(self) -> None:
        larkx_watch.AI_SENT_IDS_FILE = self._orig_ai_sent
        decision_gate.DEFAULT_AI_SENT_IDS_FILE = self._orig_dg_ai_sent
        decision_gate.DEFAULT_BINDINGS_FILE = self._orig_dg_bindings
        self.con.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # Requirement A: Group @AssistantBot & bot-replied topics -> bot reply
    # ------------------------------------------------------------------
    def test_group_at_bot_auto_routes_to_bot_in_thread(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="1000000000000000031",
            position=338,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 20,
            content="@AssistantBot 看一下 Windows 证书的问题，还有其他 Mac 打开弹密码的问题",
        )
        resolved = feishu_reply._resolve_threading(
            self.cfg_data,
            self.db_path,
            self.owner_uid,
            self.group_id,
            "1000000000000000031",
            None,
            None,
            [],
        )
        target = feishu_reply._resolve_group_bot_reply(
            self.cfg_data,
            self.db_path,
            self.group_id,
            "1000000000000000031",
            resolved,
            "auto",
            bot_chats_cache=self.bot_chats_cache_path,
        )
        self.assertIsNotNone(target)
        self.assertEqual(target["oc_chat_id"], self.group_oc)
        self.assertEqual(target["reason"], "reply_to_bot_mention")
        self.assertTrue(target["reply_in_thread"])
        self.assertEqual(target["target_numeric_id"], "1000000000000000031")

        # Verify _send_group_bot_reply invokes lark-cli im +messages-reply --as bot --reply-in-thread
        args = argparse.Namespace(
            chat_id=self.group_id,
            reply_to="1000000000000000031",
            root=None,
            quote=None,
            as_identity="auto",
            title="核查结果",
            format="auto",
            force_after_owner=True,
            live_guard_secs=180,
            source_thread="test-thread",
            summary="",
            kind="direct_reply",
            no_log=False,
            execute=True,
        )
        captured_cmds = []

        def fake_run(cmd, **kwargs):
            captured_cmds.append(cmd)
            if "+chat-messages-list" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "messages": [
                                    {
                                        "message_id": "om_test_root_338",
                                        "message_position": "338",
                                        "content": "@AssistantBot 看一下 Windows 证书的问题",
                                    }
                                ]
                            },
                        }
                    ),
                    stderr="",
                )
            if "+messages-reply" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "data": {"message_id": "om_bot_reply_1"}}),
                    stderr="",
                )
            raise AssertionError(f"Unexpected cmd: {cmd}")

        buf = io.StringIO()
        with mock.patch("subprocess.run", side_effect=fake_run), redirect_stdout(buf):
            rc = feishu_reply._send_group_bot_reply(
                target,
                "Owner，结论如下：\n1. GPO 可下发内部根证书。",
                "核查结果",
                args,
                self.cfg_data,
                self.env_cfg,
                resolved,
                om_cache_path=self.om_cache_path,
            )
        self.assertEqual(rc, 0)
        reply_cmd = [c for c in captured_cmds if "+messages-reply" in c][0]
        self.assertIn("--as", reply_cmd)
        self.assertIn("bot", reply_cmd)
        self.assertIn("--reply-in-thread", reply_cmd)
        self.assertIn("om_test_root_338", reply_cmd)
        self.assertIn("interactive", reply_cmd)
        out_json = json.loads(buf.getvalue().strip())
        self.assertEqual(out_json["identity"], "bot")
        self.assertEqual(out_json["om_reply_to"], "om_test_root_338")
        # Confirm om_id was cached for 0ms subsequent lookup
        cached = json.loads(self.om_cache_path.read_text(encoding="utf-8"))
        self.assertEqual(cached["map"]["1000000000000000031"], "om_test_root_338")

    def test_followup_in_bot_replied_topic_continues_as_bot(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="root_1",
            position=340,
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 100,
            content="这个按钮样式不对",
        )
        _insert_msg(
            self.con,
            msg_id="bot_1",
            scope="topic",
            position=-3,
            root_id="root_1",
            parent_id="root_1",
            anchor="root_1",
            sender_id=self.bot_uid,
            sender_name="AssistantBot",
            direction="in",
            create_time=now - 60,
            content="收到刘老师，已排查完成。",
        )
        _insert_msg(
            self.con,
            msg_id="followup_1",
            scope="topic",
            position=-3,
            root_id="root_1",
            parent_id="root_1",
            anchor="root_1",
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 10,
            content="那字体大小需要一起调吗？",
        )
        resolved = feishu_reply._resolve_threading(
            self.cfg_data, self.db_path, self.owner_uid, self.group_id, "followup_1", None, None, []
        )
        target = feishu_reply._resolve_group_bot_reply(
            self.cfg_data,
            self.db_path,
            self.group_id,
            "followup_1",
            resolved,
            "auto",
            bot_chats_cache=self.bot_chats_cache_path,
        )
        self.assertIsNotNone(target)
        self.assertEqual(target["reason"], "bot_active_in_topic")
        self.assertEqual(target["target_numeric_id"], "root_1")

        # --as user explicitly forces personal account
        self.assertIsNone(
            feishu_reply._resolve_group_bot_reply(
                self.cfg_data, self.db_path, self.group_id, "followup_1", resolved, "user"
            )
        )

    def test_personal_at_owner_stays_on_user_identity(self) -> None:
        _insert_msg(
            self.con,
            msg_id="owner_at_1",
            position=345,
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            content="@Owner 这个接口超时了",
        )
        resolved = feishu_reply._resolve_threading(
            self.cfg_data, self.db_path, self.owner_uid, self.group_id, "owner_at_1", None, None, []
        )
        target = feishu_reply._resolve_group_bot_reply(
            self.cfg_data,
            self.db_path,
            self.group_id,
            "owner_at_1",
            resolved,
            "auto",
            bot_chats_cache=self.bot_chats_cache_path,
        )
        self.assertIsNone(target)

    # ------------------------------------------------------------------
    # Requirement B: Continuous non-@ listening in AI / bot / bound topics
    # ------------------------------------------------------------------
    def test_inbound_non_at_followup_in_bot_replied_topic(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="t_root",
            position=400,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 120,
            content="@AssistantBot 查一下 Mac 签名",
        )
        _insert_msg(
            self.con,
            msg_id="t_bot",
            scope="topic",
            position=-3,
            root_id="t_root",
            parent_id="t_root",
            anchor="t_root",
            sender_id=self.bot_uid,
            sender_name="AssistantBot",
            direction="in",
            create_time=now - 90,
            content="已核查，当前为 ad-hoc 签名。",
        )
        last_id = int(self.con.execute("SELECT MAX(id) FROM messages").fetchone()[0])

        # Colleague follows up in topic WITHOUT any @mention
        fid = _insert_msg(
            self.con,
            msg_id="t_colleague_followup",
            scope="topic",
            position=-3,
            root_id="t_root",
            parent_id="t_root",
            anchor="t_root",
            sender_id="10002",
            sender_name="Bob",
            direction="in",
            create_time=now - 5,
            content="我这台 M3 也复现了，日志怎么导？",
        )
        # Unrelated main-stream chat (NO @mention, NOT in topic) must NOT be matched
        _insert_msg(
            self.con,
            msg_id="main_noise",
            scope="chat",
            position=401,
            sender_id="10002",
            sender_name="Bob",
            direction="in",
            create_time=now - 2,
            content="中午点外卖吗",
        )

        bot_info = decision_gate.get_bot_identity(self.cfg_data)
        rows, _ = larkx_watch._query_new_rows(
            self.db_path,
            last_id,
            chat_ids=[],
            direction="in",
            my_uid=self.owner_uid,
            inbox=True,
            mention_names=["Owner"],
            ignore_sender_ids=list(bot_info["bot_numeric_ids"]),
            ignore_sender_names=list(bot_info["bot_names"]),
            bot_mention_names=bot_info["bot_mention_names"],
            bot_mention_exclude_chat_ids=list(bot_info["bot_route_chat_ids"]),
            include_topic_followups=True,
            topic_followup_checker=lambda r: decision_gate.is_ai_or_bot_active_topic(
                self.db_path, r, cfg=self.cfg_data
            ).get("active", False),
        )
        self.assertEqual([int(r["id"]) for r in rows], [fid])

        dec = decision_gate.evaluate_row(rows[0], self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["category"], "ai_topic_followup")

    def test_inbound_non_at_followup_in_personal_ai_sent_topic_even_with_owner_sender_name(self) -> None:
        """Covers the real WS-echo case where AI reply was stored with sender_name='Owner' and msg_id in ai_sent_msg_ids.txt."""
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="p_root",
            position=410,
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 200,
            content="@Owner 登录页白屏",
        )
        _insert_msg(
            self.con,
            msg_id="p_ai_ack",
            scope="topic",
            position=-3,
            root_id="p_root",
            parent_id="p_root",
            anchor="p_root",
            sender_id=self.owner_uid,
            sender_name="Owner",  # WS echo won INSERT OR IGNORE, NOT "我"
            direction="out",
            create_time=now - 180,
            content="收到，马上看下~",
        )
        self.ai_sent_path.write_text("p_ai_ack\n", encoding="utf-8")
        last_id = int(self.con.execute("SELECT MAX(id) FROM messages").fetchone()[0])

        fid = _insert_msg(
            self.con,
            msg_id="p_followup",
            scope="topic",
            position=-3,
            root_id="p_root",
            parent_id="p_root",
            anchor="p_root",
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 5,
            content="补充一下控制台报 401",
        )
        bot_info = decision_gate.get_bot_identity(self.cfg_data)
        rows, _ = larkx_watch._query_new_rows(
            self.db_path,
            last_id,
            chat_ids=[],
            direction="in",
            my_uid=self.owner_uid,
            inbox=True,
            mention_names=["Owner"],
            ignore_sender_ids=list(bot_info["bot_numeric_ids"]),
            ignore_sender_names=list(bot_info["bot_names"]),
            bot_mention_names=bot_info["bot_mention_names"],
            bot_mention_exclude_chat_ids=list(bot_info["bot_route_chat_ids"]),
            include_topic_followups=True,
            topic_followup_checker=lambda r: decision_gate.is_ai_or_bot_active_topic(
                self.db_path, r, cfg=self.cfg_data
            ).get("active", False),
        )
        self.assertEqual([int(r["id"]) for r in rows], [fid])

        # Pure short ack in that same topic is ignored at 0ms rule layer
        _insert_msg(
            self.con,
            msg_id="p_thanks",
            scope="topic",
            position=-3,
            root_id="p_root",
            parent_id="p_root",
            anchor="p_root",
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 1,
            content="谢谢啦！",
        )
        row_thanks = self.con.execute("SELECT * FROM messages WHERE msg_id='p_thanks'").fetchone()
        self.con.row_factory = sqlite3.Row
        row_thanks = self.con.execute("SELECT * FROM messages WHERE msg_id='p_thanks'").fetchone()
        dec = decision_gate.evaluate_row(row_thanks, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "IGNORE")
        self.assertEqual(dec["category"], "ack_or_thanks")

    def test_owner_non_at_followup_in_ai_topic_and_filters(self) -> None:
        now = int(time.time())
        self.bindings_path.write_text(
            json.dumps(
                {
                    "bindings": {
                        f"topic:{self.group_id}:b_root": {
                            "thread_id": "thread-123",
                            "updated_ts": now - 60,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        _insert_msg(
            self.con,
            msg_id="b_root",
            position=420,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 120,
            content="@AssistantBot 看看证书",
        )
        _insert_msg(
            self.con,
            msg_id="b_bot_reply",
            scope="topic",
            position=-3,
            root_id="b_root",
            parent_id="b_root",
            anchor="b_root",
            sender_id=self.bot_uid,
            sender_name="AssistantBot",
            direction="in",
            create_time=now - 90,
            content="证书核查结论如下...",
        )
        last_id = int(self.con.execute("SELECT MAX(id) FROM messages").fetchone()[0])

        # 1. Owner asks a real follow-up WITHOUT @ -> MUST be captured
        id_follow = _insert_msg(
            self.con,
            msg_id="b_owner_follow",
            scope="topic",
            position=-3,
            root_id="b_root",
            parent_id="b_root",
            anchor="b_root",
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 15,
            content="那 Mac 签名申请步骤列给我",
        )
        # 2. Owner says short ack "好的" -> MUST be ignored
        _insert_msg(
            self.con,
            msg_id="b_owner_ack",
            scope="topic",
            position=-3,
            root_id="b_root",
            parent_id="b_root",
            anchor="b_root",
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 10,
            content="好的",
        )
        # 3. Owner @mentions another colleague -> MUST be ignored
        _insert_msg(
            self.con,
            msg_id="b_owner_at_human",
            scope="topic",
            position=-3,
            root_id="b_root",
            parent_id="b_root",
            anchor="b_root",
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 8,
            content="@Alice 你用你电脑也测一下",
        )
        # 4. AI's own sent reply (WS-echoed with sender_name='Owner') -> MUST be ignored (anti-loop!)
        _insert_msg(
            self.con,
            msg_id="b_ai_self_echo",
            scope="topic",
            position=-3,
            root_id="b_root",
            parent_id="b_root",
            anchor="b_root",
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 5,
            content="收到Owner，马上整理步骤~",
        )
        self.ai_sent_path.write_text("b_ai_self_echo\n", encoding="utf-8")

        matched, _ = feishu_inbox_daemon._query_outgoing_ai_summons(
            self.db_path,
            last_id,
            gate_cfg=self.cfg_data,
            bindings_file=self.bindings_path,
        )
        self.assertEqual(len(matched), 1)
        row, cat, _ = matched[0]
        self.assertEqual(int(row["id"]), id_follow)
        self.assertEqual(cat, "owner_ai_topic_followup")

    # ------------------------------------------------------------------
    # Anti-loop & Dedicated Route Exclusion Tests
    # ------------------------------------------------------------------
    def test_anti_loop_bot_own_messages_and_relay_exclusion(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="loop_root",
            position=500,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 100,
            content="@AssistantBot 测试一下",
        )
        last_id = int(self.con.execute("SELECT MAX(id) FROM messages").fetchone()[0])

        # Bot's own reply inside topic (contains text and even @AssistantBot) -> MUST NEVER re-trigger!
        bot_row_id = _insert_msg(
            self.con,
            msg_id="loop_bot_self",
            scope="topic",
            position=-3,
            root_id="loop_root",
            parent_id="loop_root",
            anchor="loop_root",
            sender_id=self.bot_uid,
            sender_name="AssistantBot",
            direction="in",
            create_time=now - 5,
            content="我是 @AssistantBot 回复的内容，绝对不能触发自己",
        )
        # Colleague @AssistantBot inside Model Gateway Group (dedicated bot_group_routes) -> MUST NOT trigger main_inbox!
        _insert_msg(
            self.con,
            msg_id="relay_at_bot",
            chat_id=self.relay_group_id,
            chat_name="Model Gateway Group",
            position=700,
            sender_id="10009",
            sender_name="Charlie",
            direction="in",
            create_time=now - 4,
            content="@AssistantBot 查下渠道状态",
        )
        # Owner @AssistantBot inside Model Gateway Group -> MUST NOT trigger main_inbox!
        _insert_msg(
            self.con,
            msg_id="relay_owner_at_bot",
            chat_id=self.relay_group_id,
            chat_name="Model Gateway Group",
            position=701,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 3,
            content="@AssistantBot 重试一下",
        )
        # Colleague @AssistantBot in Product App (NOT in bot_group_routes) -> MUST trigger main_inbox!
        ok_bot_id = _insert_msg(
            self.con,
            msg_id="mw_colleague_at_bot",
            position=501,
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 2,
            content="@AssistantBot 帮我看看打包版本",
        )

        bot_info = decision_gate.get_bot_identity(self.cfg_data)
        rows, _ = larkx_watch._query_new_rows(
            self.db_path,
            last_id,
            chat_ids=[],
            direction="in",
            my_uid=self.owner_uid,
            inbox=True,
            mention_names=["Owner"],
            ignore_sender_ids=list(bot_info["bot_numeric_ids"]),
            ignore_sender_names=list(bot_info["bot_names"]),
            bot_mention_names=bot_info["bot_mention_names"],
            bot_mention_exclude_chat_ids=list(bot_info["bot_route_chat_ids"]),
            include_topic_followups=True,
            topic_followup_checker=lambda r: decision_gate.is_ai_or_bot_active_topic(
                self.db_path, r, cfg=self.cfg_data
            ).get("active", False),
        )
        self.assertEqual([int(r["id"]) for r in rows], [ok_bot_id])

        # decision_gate layer also independently blocks bot_self_echo
        self.con.row_factory = sqlite3.Row
        bot_row = self.con.execute("SELECT * FROM messages WHERE id = ?", (bot_row_id,)).fetchone()
        dec_bot = decision_gate.evaluate_row(bot_row, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec_bot["action"], "IGNORE")
        self.assertEqual(dec_bot["category"], "bot_self_echo")

        # Outgoing query must NOT pick up relay_owner_at_bot
        out_matched, _ = feishu_inbox_daemon._query_outgoing_ai_summons(
            self.db_path, last_id, gate_cfg=self.cfg_data
        )
        self.assertEqual(out_matched, [])

        # Colleague @AssistantBot in Product App gets WAKE(inbound_bot_summon)
        dec_ok = decision_gate.evaluate_row(rows[0], self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec_ok["action"], "WAKE")
        self.assertEqual(dec_ok["category"], "inbound_bot_summon")

    # ------------------------------------------------------------------
    # Smart live_chat_guard in multi-turn AI/bot topics
    # ------------------------------------------------------------------
    def test_live_chat_guard_multiturn_topic_behavior(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="g_root",
            position=600,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 100,
            content="@AssistantBot 查一下 Mac 签名",
        )
        _insert_msg(
            self.con,
            msg_id="g_bot_1",
            scope="topic",
            position=-3,
            root_id="g_root",
            parent_id="g_root",
            anchor="g_root",
            sender_id=self.bot_uid,
            sender_name="AssistantBot",
            direction="in",
            create_time=now - 80,
            content="核查结果...",
        )
        # Owner asks a non-@ follow-up in topic
        _insert_msg(
            self.con,
            msg_id="g_owner_f1",
            scope="topic",
            position=-3,
            root_id="g_root",
            parent_id="g_root",
            anchor="g_root",
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 50,
            content="那证书费用多少？",
        )
        # Replying directly to g_owner_f1 must NOT be blocked by g_owner_f1 itself
        guard_self = larkx_watch._check_owner_live_chat_guard(
            self.env_cfg,
            chat_id=self.group_id,
            quote_id=None,
            effective_root_id="g_root",
            reply_in_thread=True,
            live_guard_secs=180,
            reply_to_msg_id="g_owner_f1",
            bot_sender_ids={self.bot_uid},
            bot_sender_names={"AssistantBot", "AvatarBot"},
        )
        self.assertIsNone(guard_self)

        # Bot replies to g_owner_f1
        _insert_msg(
            self.con,
            msg_id="g_bot_2",
            scope="topic",
            position=-3,
            root_id="g_root",
            parent_id="g_root",
            anchor="g_root",
            sender_id=self.bot_uid,
            sender_name="AssistantBot",
            direction="in",
            create_time=now - 35,
            content="Apple Developer 账号 $99/年。",
        )
        # Colleague follows up 20s later -> g_owner_f1 was already answered by bot, so NOT blocked!
        _insert_msg(
            self.con,
            msg_id="g_colleague_1",
            scope="topic",
            position=-3,
            root_id="g_root",
            parent_id="g_root",
            anchor="g_root",
            sender_id="10001",
            sender_name="Alice",
            direction="in",
            create_time=now - 15,
            content="那 Windows EV 证书呢？",
        )
        guard_colleague_ok = larkx_watch._check_owner_live_chat_guard(
            self.env_cfg,
            chat_id=self.group_id,
            quote_id=None,
            effective_root_id="g_root",
            reply_in_thread=True,
            live_guard_secs=180,
            reply_to_msg_id="g_colleague_1",
            bot_sender_ids={self.bot_uid},
            bot_sender_names={"AssistantBot", "AvatarBot"},
        )
        self.assertIsNone(guard_colleague_ok)

        # Now owner manually steps in AFTER g_colleague_1 -> MUST BLOCK!
        _insert_msg(
            self.con,
            msg_id="g_owner_takeover",
            scope="topic",
            position=-3,
            root_id="g_root",
            parent_id="g_root",
            anchor="g_root",
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 5,
            content="Windows 这个我等下直接跟行政沟通买",
        )
        guard_takeover = larkx_watch._check_owner_live_chat_guard(
            self.env_cfg,
            chat_id=self.group_id,
            quote_id=None,
            effective_root_id="g_root",
            reply_in_thread=True,
            live_guard_secs=180,
            reply_to_msg_id="g_colleague_1",
            bot_sender_ids={self.bot_uid},
            bot_sender_names={"AssistantBot", "AvatarBot"},
        )
        self.assertIsNotNone(guard_takeover)
        self.assertEqual(guard_takeover["aborted"], "live_chat_guard")

    def test_long_owner_bot_mention_and_non_bot_group_fallback(self) -> None:
        now = int(time.time())
        long_prompt = "@AssistantBot " + ("请帮我排查这个 Windows 证书与 macOS 钥匙串弹窗的详细原因并给出域名与域控方案，" * 5)
        self.assertGreater(len(long_prompt), 160)
        rid = _insert_msg(
            self.con,
            msg_id="long_bot_1",
            position=650,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 5,
            content=long_prompt,
        )
        matched, _ = feishu_inbox_daemon._query_outgoing_ai_summons(
            self.db_path, 0, gate_cfg=self.cfg_data
        )
        self.assertEqual([int(r["id"]) for r, _, _ in matched], [rid])

        # Group without bot: --as auto falls back to None (user mode), --as bot returns BOT_NOT_IN_CHAT
        _insert_msg(
            self.con,
            msg_id="nobot_1",
            chat_id=self.no_bot_group_id,
            chat_name="无机器人测试群",
            position=10,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 2,
            content="@AssistantBot 帮我看看",
        )
        resolved = feishu_reply._resolve_threading(
            self.cfg_data, self.db_path, self.owner_uid, self.no_bot_group_id, "nobot_1", None, None, []
        )
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout='{"ok":true,"data":{"chats":[]}}', stderr="")):
            auto_target = feishu_reply._resolve_group_bot_reply(
                self.cfg_data,
                self.db_path,
                self.no_bot_group_id,
                "nobot_1",
                resolved,
                "auto",
                bot_chats_cache=self.bot_chats_cache_path,
            )
            self.assertIsNone(auto_target)

            strict_target = feishu_reply._resolve_group_bot_reply(
                self.cfg_data,
                self.db_path,
                self.no_bot_group_id,
                "nobot_1",
                resolved,
                "bot",
                bot_chats_cache=self.bot_chats_cache_path,
            )
            self.assertIsNotNone(strict_target)
            self.assertEqual(strict_target.get("error"), "BOT_NOT_IN_CHAT")

    def test_router_state_enriches_reply_identity(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="en_root",
            position=660,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 30,
            content="@AssistantBot 排查一下",
        )
        ev_bot = {
            "id": 1,
            "msg_id": "en_root",
            "chat_id": self.group_id,
            "chat_name": "Product Feedback Group",
            "chat_type": "GROUP",
            "sender_id": self.owner_uid,
            "sender_name": "Owner",
            "direction": "out",
            "root_id": "",
            "anchor": "",
            "content": "@AssistantBot 排查一下",
            "gate": {"category": "owner_ai_summon"},
        }
        ev_user = {
            "id": 2,
            "msg_id": "en_u1",
            "chat_id": self.group_id,
            "chat_name": "Product Feedback Group",
            "chat_type": "GROUP",
            "sender_id": "10001",
            "sender_name": "Alice",
            "direction": "in",
            "root_id": "",
            "anchor": "",
            "content": "@Owner 帮我看下",
            "gate": {"category": "work_issue"},
        }
        with mock.patch.object(router_state.larkx_watch, "EnvConfig", return_value=self.env_cfg):
            enriched = router_state._enrich_events([ev_bot, ev_user], self.cfg_data)
        self.assertEqual(enriched[0]["reply_identity"], "bot")
        self.assertTrue(enriched[0]["bot_summon"])
        self.assertEqual(enriched[1]["reply_identity"], "user")
        self.assertFalse(enriched[1]["bot_summon"])

    def test_group_bot_defaults_to_schema2_card_and_fallback(self) -> None:
        now = int(time.time())
        _insert_msg(
            self.con,
            msg_id="card_root_1",
            position=700,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now - 10,
            content="@AssistantBot 帮我看下这个短问题",
        )
        resolved = feishu_reply._resolve_threading(
            self.cfg_data, self.db_path, self.owner_uid, self.group_id, "card_root_1", None, None, []
        )
        target = feishu_reply._resolve_group_bot_reply(
            self.cfg_data,
            self.db_path,
            self.group_id,
            "card_root_1",
            resolved,
            "auto",
            bot_chats_cache=self.bot_chats_cache_path,
        )
        self.assertIsNotNone(target)

        # 1. Short untitled formal group reply (<=120 chars, no markdown) -> STILL defaults to Schema 2.0 Card!
        args_short = argparse.Namespace(
            chat_id=self.group_id,
            reply_to="card_root_1",
            root=None,
            quote=None,
            as_identity="auto",
            title=None,
            format="auto",
            force_after_owner=True,
            live_guard_secs=180,
            source_thread="t1",
            summary="",
            kind="direct_reply",
            no_log=True,
            execute=True,
        )
        seen_cmds = []
        seen_inputs = []

        def fake_run_ok(cmd, **kwargs):
            seen_cmds.append(cmd)
            seen_inputs.append(kwargs.get("input", ""))
            if "+chat-messages-list" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "data": {"messages": [{"message_id": "om_card_700", "message_position": "700", "content": "@AssistantBot"}]}}),
                    stderr="",
                )
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "data": {"message_id": "om_sent_card"}}), stderr="")

        buf = io.StringIO()
        with mock.patch("subprocess.run", side_effect=fake_run_ok), redirect_stdout(buf):
            rc = feishu_reply._send_group_bot_reply(
                target,
                'Product App v2.1.5 已正式发布！<at user_id="ou_12345">刘老师</at>请升级体验～',
                None,
                args_short,
                self.cfg_data,
                self.env_cfg,
                resolved,
                om_cache_path=self.om_cache_path,
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue().strip())
        self.assertEqual(out["format"], "bot_card")
        reply_cmd = [c for c in seen_cmds if "+messages-reply" in c][0]
        self.assertIn("interactive", reply_cmd)
        card_payload = json.loads([inp for c, inp in zip(seen_cmds, seen_inputs) if "+messages-reply" in c][0])
        self.assertEqual(card_payload["schema"], "2.0")
        self.assertIn("<at id=ou_12345></at>", card_payload["body"]["elements"][0]["content"])

        # 2. Untitled instant_ack stays lightweight markdown (not card)
        args_ack = argparse.Namespace(**{**vars(args_short), "kind": "instant_ack", "execute": False})
        buf_ack = io.StringIO()
        with redirect_stdout(buf_ack):
            rc_ack = feishu_reply._send_group_bot_reply(
                target,
                "收到，马上核查~",
                None,
                args_ack,
                self.cfg_data,
                self.env_cfg,
                resolved,
                om_cache_path=self.om_cache_path,
            )
        self.assertEqual(rc_ack, 0)
        self.assertEqual(json.loads(buf_ack.getvalue())["format"], "bot_markdown")

        # 3. Direct group broadcast (--as bot, no reply_to) -> defaults to Schema 2.0 Card (+messages-send)
        direct_resolved = feishu_reply._resolve_threading(
            self.cfg_data, self.db_path, self.owner_uid, self.group_id, None, None, None, []
        )
        direct_target = feishu_reply._resolve_group_bot_reply(
            self.cfg_data, self.db_path, self.group_id, None, direct_resolved, "bot"
        )
        args_direct = argparse.Namespace(**{**vars(args_short), "reply_to": None, "as_identity": "bot", "title": "Product App v2.1.6 已发布", "execute": False})
        buf_dir = io.StringIO()
        with redirect_stdout(buf_dir):
            rc_dir = feishu_reply._send_group_bot_reply(
                direct_target,
                "本次修复了若干细节问题，请点击检查更新。",
                "Product App v2.1.6 已发布",
                args_direct,
                self.cfg_data,
                self.env_cfg,
                direct_resolved,
                om_cache_path=self.om_cache_path,
            )
        self.assertEqual(rc_dir, 0)
        dir_out = json.loads(buf_dir.getvalue())
        self.assertEqual(dir_out["mode"], "group_bot_direct_message")
        self.assertEqual(dir_out["format"], "bot_card")
        self.assertIn("+messages-send", dir_out["cmd"])
        self.assertEqual(json.loads(dir_out["preview"])["header"]["template"], "green")

        # 4. Card send failure automatically falls back to --markdown
        fb_calls = []

        def fake_run_fallback(cmd, **kwargs):
            fb_calls.append(cmd)
            if "interactive" in cmd:
                return mock.Mock(returncode=1, stdout="", stderr="card error")
            return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "data": {"message_id": "om_fb_md"}}), stderr="")

        buf_fb = io.StringIO()
        with mock.patch("subprocess.run", side_effect=fake_run_fallback), redirect_stdout(buf_fb):
            rc_fb = feishu_reply._send_group_bot_reply(
                target,
                "卡片降级回退验证消息",
                "排查结论",
                args_short,
                self.cfg_data,
                self.env_cfg,
                resolved,
                om_cache_path=self.om_cache_path,
            )
        self.assertEqual(rc_fb, 0)
        self.assertEqual(len(fb_calls), 2)
        self.assertIn("--markdown", fb_calls[1])
        self.assertEqual(json.loads(buf_fb.getvalue().strip())["format"], "bot_markdown_fallback")

    def test_work_category_never_swallowed_on_high_conf_ignore(self) -> None:
        """Regression test: work_issue/work_request with IGNORE >=0.85 must still WAKE."""
        def fake_urlopen_factory(action_choice: str, cat_choice: str, conf: float):
            payload = json.dumps({
                "answers": {
                    "action": {"choice": action_choice, "confidence": conf},
                    "category": {"choice": cat_choice, "confidence": 0.92},
                }
            }).encode("utf-8")
            cm = mock.MagicMock()
            cm.__enter__.return_value.read.return_value = payload
            cm.__exit__.return_value = False
            return mock.Mock(return_value=cm)

        # 1. work_issue with 0.8536 and 0.8937 IGNORE -> MUST WAKE unconditionally
        for cat, conf in (("work_issue", 0.8536), ("work_issue", 0.8937), ("work_request", 0.95)):
            with mock.patch("urllib.request.urlopen", fake_urlopen_factory("IGNORE", cat, conf)):
                res = decision_gate._call_decisions_api(
                    base_url="https://example.invalid/v1",
                    api_key="test-key",
                    model="gemini-decision-1",
                    timeout_secs=5.0,
                    user_prompt="test",
                )
            self.assertEqual(res["action"], "WAKE", f"{cat}@{conf} must WAKE")
            self.assertEqual(res["category"], cat)
            self.assertIn("decisions_work_cat_wake", res["reason"])

        # 2. banter / ack_or_thanks with high-conf IGNORE -> STILL IGNORE
        for cat, conf in (("banter", 0.95), ("ack_or_thanks", 0.96)):
            with mock.patch("urllib.request.urlopen", fake_urlopen_factory("IGNORE", cat, conf)):
                res = decision_gate._call_decisions_api(
                    base_url="https://example.invalid/v1",
                    api_key="test-key",
                    model="gemini-decision-1",
                    timeout_secs=5.0,
                    user_prompt="test",
                )
            self.assertEqual(res["action"], "IGNORE", f"{cat}@{conf} should remain IGNORE")

    def test_p2p_media_attachments_wake_at_layer1_without_stickers_or_group_noise(self) -> None:
        """Regression test: P2P screenshots/videos/files WAKE at Layer 1; stickers & group non-@ media do not."""
        now_ts = int(time.time())
        p2p_chat = "1000000000000000030"
        llm_spy = mock.Mock(return_value={"action": "IGNORE", "category": "banter", "route_hint": "", "reason": "spy"})

        with mock.patch.object(decision_gate, "_call_decision_model", llm_spy):
            # 1. P2P POST with [图片] -> Layer 1 WAKE
            r_post = {
                "id": 8135, "msg_id": "m_post_img", "chat_id": p2p_chat, "chat_name": "全玉倩",
                "chat_type": 1, "sender_id": "u_qyq", "sender_name": "全玉倩",
                "msg_type_name": "POST", "content": "[富文本] \n[图片][图片]老师为啥一直给我弹这个呀",
                "create_time": now_ts,
            }
            dec1 = decision_gate.evaluate_row(r_post, self.db_path, config_path=self.cfg_path)
            self.assertEqual(dec1["action"], "WAKE")
            self.assertEqual(dec1["layer"], "rule")
            self.assertEqual(dec1["category"], "p2p_media_attachment")

            # 2. P2P MEDIA (9.9s video) -> Layer 1 WAKE
            r_video = {
                "id": 8138, "msg_id": "m_vid", "chat_id": p2p_chat, "chat_name": "全玉倩",
                "chat_type": 1, "sender_id": "u_qyq", "sender_name": "全玉倩",
                "msg_type_name": "MEDIA", "content": "[视频] 18446744072730364350.mp4 (时长9.9s)",
                "create_time": now_ts,
            }
            dec2 = decision_gate.evaluate_row(r_video, self.db_path, config_path=self.cfg_path)
            self.assertEqual(dec2["action"], "WAKE")
            self.assertEqual(dec2["layer"], "rule")
            self.assertEqual(dec2["category"], "p2p_media_attachment")

            # 3. P2P IMAGE & FILE -> Layer 1 WAKE
            for mtype, body in (("IMAGE", "[图片] key=img_1"), ("FILE", "[文件] error.log")):
                r_m = {
                    "id": 8140, "msg_id": f"m_{mtype}", "chat_id": p2p_chat, "chat_name": "全玉倩",
                    "chat_type": 1, "sender_id": "u_qyq", "sender_name": "全玉倩",
                    "msg_type_name": mtype, "content": body, "create_time": now_ts,
                }
                dec_m = decision_gate.evaluate_row(r_m, self.db_path, config_path=self.cfg_path)
                self.assertEqual(dec_m["action"], "WAKE")
                self.assertEqual(dec_m["layer"], "rule")
                self.assertEqual(dec_m["category"], "p2p_media_attachment")

            self.assertEqual(llm_spy.call_count, 0)

            # 4. P2P STICKER & GROUP IMAGE (non-topic) MUST NOT hit Layer 1 p2p_media_attachment
            r_sticker = {
                "id": 8141, "msg_id": "m_stk", "chat_id": p2p_chat, "chat_name": "全玉倩",
                "chat_type": 1, "sender_id": "u_qyq", "sender_name": "全玉倩",
                "msg_type_name": "STICKER", "content": "[表情包]", "create_time": now_ts,
            }
            r_group_img = {
                "id": 8142, "msg_id": "m_grp_img", "chat_id": self.group_id, "chat_name": "测试群",
                "chat_type": 2, "sender_id": "u_other", "sender_name": "某同事",
                "msg_type_name": "IMAGE", "content": "[图片] meme.png", "create_time": now_ts,
            }
            with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}):
                dec_stk = decision_gate.evaluate_row(r_sticker, self.db_path, config_path=self.cfg_path)
                dec_grp = decision_gate.evaluate_row(r_group_img, self.db_path, config_path=self.cfg_path)
            self.assertEqual(dec_stk["action"], "IGNORE")
            self.assertEqual(dec_grp["action"], "IGNORE")
            self.assertEqual(llm_spy.call_count, 2)

    def test_group_post_at_owner_with_media_wakes_at_layer1_regression_9039(self) -> None:
        """Regression test for #9039: group POST with @Owner + media wakes at Layer 1; non-media/ack/probe stay gated."""
        now_ts = int(time.time())
        test_group_id = "1000000000000000032"
        last_id = int(self.con.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0])

        # Exact reproduction of id=9039 from QA Automation Test Group
        rid_9039 = _insert_msg(
            self.con,
            msg_id="1000000000000000033",
            chat_id=test_group_id,
            chat_name="QA Automation Test Group",
            chat_type=2,
            scope="chat",
            position=17,
            sender_id="1000000000000000022",
            sender_name="Dave",
            direction="in",
            msg_type=2,
            msg_type_name="POST",
            create_time=now_ts - 5,
            content="[富文本] \n流程卡住了哈哈哈@Owner \n[图片]",
        )

        # 1. Verify _query_new_rows picks up #9039
        bot_info = decision_gate.get_bot_identity(self.cfg_data)
        rows, _ = larkx_watch._query_new_rows(
            self.db_path,
            last_id,
            chat_ids=[],
            direction="in",
            my_uid=self.owner_uid,
            inbox=True,
            mention_names=["Owner"],
            include_at_all=False,
            ignore_sender_ids=list(bot_info["bot_numeric_ids"]),
            ignore_sender_names=list(bot_info["bot_names"]),
            bot_mention_names=bot_info["bot_mention_names"],
            bot_mention_exclude_chat_ids=list(bot_info["bot_route_chat_ids"]),
            include_topic_followups=True,
        )
        self.assertEqual([int(r["id"]) for r in rows], [rid_9039])

        llm_spy = mock.Mock(
            return_value={"action": "IGNORE", "category": "banter", "route_hint": "", "reason": "spy"}
        )
        with mock.patch.object(decision_gate, "_call_decision_model", llm_spy):
            # 2. #9039 MUST WAKE at Layer 1 without hitting text-only LLM classifier
            dec_9039 = decision_gate.evaluate_row(rows[0], self.db_path, config_path=self.cfg_path)
            self.assertEqual(dec_9039["action"], "WAKE")
            self.assertEqual(dec_9039["layer"], "rule")
            self.assertEqual(dec_9039["category"], "group_mention_media")

            # 3. Similar group POST @Owner media variants also WAKE at Layer 1
            positive_cases = [
                ("m_bare_img", 2, 2, "POST", "[富文本] \n@Owner \n[图片]"),
                ("m_video", 2, 2, "POST", "[富文本] \n[视频]@Owner 看看这段录屏"),
                ("m_file", 3, 2, "POST", "[富文本] \n@Owner [文件] 报错日志发你了"),
                ("m_type2_empty_name", 2, 2, "", "[富文本] \n@Owner 卡住了\n[图片]"),
            ]
            for mid, ctype, mtype, mtype_name, body in positive_cases:
                r = {
                    "id": 9100,
                    "msg_id": mid,
                    "chat_id": test_group_id,
                    "chat_name": "QA Automation Test Group",
                    "chat_type": ctype,
                    "sender_id": "1000000000000000022",
                    "sender_name": "Dave",
                    "msg_type": mtype,
                    "msg_type_name": mtype_name,
                    "content": body,
                    "create_time": now_ts,
                }
                dec = decision_gate.evaluate_row(r, self.db_path, config_path=self.cfg_path)
                self.assertEqual(dec["action"], "WAKE", f"{mid} must WAKE at Layer 1")
                self.assertEqual(dec["layer"], "rule", f"{mid} must hit Layer 1 rule")
                self.assertEqual(dec["category"], "group_mention_media", f"{mid} category mismatch")

            self.assertEqual(llm_spy.call_count, 0)

            # 4. Negative cases MUST NOT bypass Layer 2 via group_mention_media
            negative_cases = [
                ("m_text_only_post", 2, "POST", "[富文本] \n@Owner 感谢老师分享！"),
                ("m_other_at_img", 2, "POST", "[富文本] \n@汪屹 \n[图片]自动推还是新人确认后再推"),
                ("m_short_ack_img", 2, "POST", "[富文本] \n@Owner 哈哈哈哈\n[图片]"),
                ("m_bot_probe_img", 2, "POST", "[富文本] \n@Owner 你是不是机器人\n[图片]"),
            ]
            with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}):
                for mid, ctype, mtype_name, body in negative_cases:
                    r = {
                        "id": 9200,
                        "msg_id": mid,
                        "chat_id": test_group_id,
                        "chat_name": "QA Automation Test Group",
                        "chat_type": ctype,
                        "sender_id": "1000000000000000022",
                        "sender_name": "Dave",
                        "msg_type": 2,
                        "msg_type_name": mtype_name,
                        "content": body,
                        "create_time": now_ts,
                    }
                    dec = decision_gate.evaluate_row(r, self.db_path, config_path=self.cfg_path)
                    self.assertEqual(dec["action"], "IGNORE", f"{mid} must fall through to Layer 2")
            self.assertEqual(llm_spy.call_count, len(negative_cases))

    def test_bot_alias_main_inbox_trigger_and_anti_loop(self) -> None:
        """Verify renamed bot「AvatarBot」triggers main_inbox / auto bot reply / anti-loop while keeping「AssistantBot」fallback."""
        now_ts = int(time.time())

        # 0. Identity config cleanly loads configured aliases (and stays empty when unconfigured)
        bi_empty = decision_gate.get_bot_identity({})
        self.assertEqual(bi_empty["bot_names"], set())
        self.assertEqual(bi_empty["bot_mention_names"], [])

        bi_dual = decision_gate.get_bot_identity(
            {"bot_identity": {"bot_name": "AvatarBot", "mention_names": ["AvatarBot", "AssistantBot"]}}
        )
        self.assertIn("AvatarBot", bi_dual["bot_names"])
        self.assertIn("AssistantBot", bi_dual["bot_names"])
        self.assertIn("AvatarBot", bi_dual["bot_mention_names"])
        self.assertIn("AssistantBot", bi_dual["bot_mention_names"])

        cfg_xb = json.loads(json.dumps(self.cfg_data))
        cfg_xb["owner_bot_dm"]["bot_name"] = "AvatarBot"
        cfg_xb["bot_identity"]["bot_name"] = "AvatarBot"
        cfg_xb["bot_identity"]["mention_names"] = ["AvatarBot", "AssistantBot"]
        cfg_xb["bot_group_routes"][0]["bot_name"] = "AvatarBot"
        cfg_xb["bot_group_routes"][0]["mention_names"] = ["AvatarBot", "AssistantBot"]
        cfg_xb_path = self.tmp_dir / "feishu-inbox-config-alias.json"
        cfg_xb_path.write_text(json.dumps(cfg_xb, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1. Colleague @AvatarBot in Product App -> picked up & WAKE (inbound_bot_summon)
        rid_xb_q = _insert_msg(
            self.con,
            msg_id="1000000000000002001",
            chat_id=self.group_id,
            chat_name="Product Feedback Group",
            chat_type=2,
            scope="chat",
            position=501,
            sender_id="1000000000000001001",
            sender_name="Eve",
            direction="in",
            create_time=now_ts - 30,
            content="@AvatarBot 帮忙看下最新客户端打包日志",
        )
        # 2. Bot「AvatarBot」own reply (even with non-matching sender_id to verify name-based anti-loop)
        rid_xb_self = _insert_msg(
            self.con,
            msg_id="1000000000000002002",
            chat_id=self.group_id,
            chat_name="Product Feedback Group",
            chat_type=2,
            scope="topic",
            position=-3,
            root_id="1000000000000002001",
            parent_id="1000000000000002001",
            anchor="1000000000000002001",
            sender_id="9999999999999999999",
            sender_name="AvatarBot",
            direction="in",
            create_time=now_ts - 20,
            content="我是 @AvatarBot 发出的回复，绝不能自循环",
        )
        # 3. Colleague non-@ follow-up inside topic after「AvatarBot」replied -> WAKE & auto bot reply
        rid_xb_follow = _insert_msg(
            self.con,
            msg_id="1000000000000002003",
            chat_id=self.group_id,
            chat_name="Product Feedback Group",
            chat_type=2,
            scope="topic",
            position=-3,
            root_id="1000000000000002001",
            parent_id="1000000000000002002",
            anchor="1000000000000002001",
            sender_id="1000000000000001001",
            sender_name="Eve",
            direction="in",
            create_time=now_ts - 10,
            content="那 macOS 签名脚本也顺便看下？",
        )
        # 4. Colleague @AvatarBot in Model Gateway Group (dedicated bot_group_routes) -> MUST NOT enter main_inbox
        rid_relay_xb = _insert_msg(
            self.con,
            msg_id="1000000000000002004",
            chat_id=self.relay_group_id,
            chat_name="Model Gateway Group",
            chat_type=2,
            scope="chat",
            position=801,
            sender_id="1000000000000001002",
            sender_name="Charlie",
            direction="in",
            create_time=now_ts - 5,
            content="@AvatarBot 帮我查下 gpt 渠道额度",
        )
        # 5. Owner @AvatarBot in Product App -> owner_ai_summon & not blocked by live_chat_guard
        rid_owner_xb = _insert_msg(
            self.con,
            msg_id="1000000000000002005",
            chat_id=self.group_id,
            chat_name="Product Feedback Group",
            chat_type=2,
            scope="chat",
            position=502,
            sender_id=self.owner_uid,
            sender_name="Owner",
            direction="out",
            create_time=now_ts - 2,
            content="@AvatarBot 排查下最新的安装器报错",
        )

        bot_info = decision_gate.get_bot_identity(cfg_xb)
        rows, _ = larkx_watch._query_new_rows(
            self.db_path,
            0,
            chat_ids=[],
            direction="in",
            my_uid=self.owner_uid,
            inbox=True,
            mention_names=["Owner"],
            include_at_all=False,
            ignore_sender_ids=list(bot_info["bot_numeric_ids"]),
            ignore_sender_names=list(bot_info["bot_names"]),
            bot_mention_names=bot_info["bot_mention_names"],
            bot_mention_exclude_chat_ids=list(bot_info["bot_route_chat_ids"]),
            include_topic_followups=True,
            topic_followup_checker=lambda r: decision_gate.is_ai_or_bot_active_topic(
                self.db_path, r, cfg=cfg_xb, bindings_file=self.bindings_path, ai_sent_ids=set()
            ).get("active", False),
        )
        matched_ids = [int(r["id"]) for r in rows]
        self.assertIn(rid_xb_q, matched_ids)
        self.assertIn(rid_xb_follow, matched_ids)
        self.assertNotIn(rid_xb_self, matched_ids)
        self.assertNotIn(rid_relay_xb, matched_ids)

        # Gate checks
        dec_q = decision_gate.evaluate_row(
            next(r for r in rows if int(r["id"]) == rid_xb_q), self.db_path, config_path=cfg_xb_path
        )
        self.assertEqual(dec_q["action"], "WAKE")
        self.assertEqual(dec_q["category"], "inbound_bot_summon")

        dec_self = decision_gate.evaluate_row(
            {
                "id": rid_xb_self,
                "msg_id": "1000000000000002002",
                "chat_id": self.group_id,
                "chat_name": "Product Feedback Group",
                "chat_type": 2,
                "sender_id": "9999999999999999999",
                "sender_name": "AvatarBot",
                "msg_type_name": "TEXT",
                "content": "我是 @AvatarBot 发出的回复，绝不能自循环",
                "create_time": now_ts - 20,
            },
            self.db_path,
            config_path=cfg_xb_path,
        )
        self.assertEqual(dec_self["action"], "IGNORE")
        self.assertEqual(dec_self["category"], "bot_self_echo")

        dec_follow = decision_gate.evaluate_row(
            next(r for r in rows if int(r["id"]) == rid_xb_follow), self.db_path, config_path=cfg_xb_path
        )
        self.assertEqual(dec_follow["action"], "WAKE")
        self.assertEqual(dec_follow["category"], "ai_topic_followup")

        # Outgoing owner @AvatarBot summon
        out_matched, _ = feishu_inbox_daemon._query_outgoing_ai_summons(
            self.db_path, 0, gate_cfg=cfg_xb, ai_sent_ids=set(), bindings_file=self.bindings_path
        )
        self.assertIn(rid_owner_xb, [int(r["id"]) for r, _, _ in out_matched])
        self.assertTrue(larkx_watch._is_owner_summon_for_guard("@AvatarBot 帮查下", {"AvatarBot", "AssistantBot"}))
        self.assertTrue(larkx_watch._is_owner_summon_for_guard("@AssistantBot 帮查下", {"AvatarBot", "AssistantBot"}))
        self.assertTrue(
            feishu_inbox_daemon._is_outgoing_ai_summon(
                {"content": "@AvatarBot 查下日志", "msg_type_name": "TEXT", "msg_type": 4},
                bot_mention_names=["AvatarBot", "AssistantBot"],
            )
        )
        self.assertTrue(
            feishu_inbox_daemon._is_outgoing_ai_summon(
                {"content": "@AssistantBot 查下日志", "msg_type_name": "TEXT", "msg_type": 4},
                bot_mention_names=["AvatarBot", "AssistantBot"],
            )
        )

        # feishu_reply --as auto routes both @AvatarBot mention and AvatarBot-replied topic to bot card
        res_q = feishu_reply._resolve_threading(
            cfg_xb, self.db_path, self.owner_uid, self.group_id, "1000000000000002001", None, None, []
        )
        bot_target_q = feishu_reply._resolve_group_bot_reply(
            cfg_xb, self.db_path, self.group_id, "1000000000000002001", res_q, "auto"
        )
        self.assertIsNotNone(bot_target_q)
        self.assertEqual(bot_target_q["reason"], "reply_to_bot_mention")
        self.assertEqual(bot_target_q["bot_name"], "AvatarBot")

        res_f = feishu_reply._resolve_threading(
            cfg_xb, self.db_path, self.owner_uid, self.group_id, "1000000000000002003", None, None, []
        )
        bot_target_f = feishu_reply._resolve_group_bot_reply(
            cfg_xb, self.db_path, self.group_id, "1000000000000002003", res_f, "auto"
        )
        self.assertIsNotNone(bot_target_f)
        self.assertEqual(bot_target_f["reason"], "bot_active_in_topic")
        self.assertEqual(bot_target_f["bot_name"], "AvatarBot")

    def test_dedicated_bot_group_reply_forces_reply_in_thread(self) -> None:
        """Verify Model Gateway Group (and any bot_group_routes with reply_in_thread=True) passes --reply-in-thread."""
        now_ts = int(time.time())
        _insert_msg(
            self.con,
            msg_id="1000000000000003101",
            chat_id=self.relay_group_id,
            chat_name="Model Gateway Group",
            chat_type=2,
            scope="chat",
            position=701,
            sender_id="1000000000000001002",
            sender_name="Charlie",
            direction="in",
            create_time=now_ts - 5,
            content="@AvatarBot 给示例渠道 API 加上新的语音模型配置",
        )

        # Even if force_topic_chat_ids omits relay_group_id, bot_group_routes.reply_in_thread=True forces in-thread reply
        cfg_route_only = json.loads(json.dumps(self.cfg_data))
        cfg_route_only["bot_identity"]["mention_names"] = ["AvatarBot", "AssistantBot"]
        cfg_route_only["bot_group_routes"][0]["reply_in_thread"] = True
        cfg_route_only["permissions"]["reply_threading_policy"]["force_topic_chat_ids"] = [self.group_id]

        for as_mode in ("auto", "bot"):
            resolved = feishu_reply._resolve_threading(
                cfg_route_only, self.db_path, self.owner_uid, self.relay_group_id, "1000000000000003101", None, None, []
            )
            self.assertEqual(resolved["root"], "1000000000000003101")
            self.assertEqual(resolved["mode"], "create_topic_reply")

            bot_target = feishu_reply._resolve_group_bot_reply(
                cfg_route_only, self.db_path, self.relay_group_id, "1000000000000003101", resolved, as_mode
            )
            self.assertIsNotNone(bot_target)
            self.assertTrue(bot_target["reply_in_thread"])

            args = argparse.Namespace(
                chat_id=self.relay_group_id,
                reply_to="1000000000000003101",
                quote=None,
                as_identity=as_mode,
                title="核查同步",
                format="auto",
                force_after_owner=True,
                live_guard_secs=0,
                source_thread="test",
                summary="",
                kind="direct_reply",
                no_log=True,
                execute=False,
            )
            env_cfg = mock.Mock(db_path=self.db_path)
            buf = io.StringIO()
            with (
                mock.patch.object(feishu_reply, "_resolve_om_message_id", return_value="om_relay_701"),
                redirect_stdout(buf),
            ):
                rc = feishu_reply._send_group_bot_reply(
                    bot_target=bot_target,
                    text="测试回复正文",
                    title="核查同步",
                    args=args,
                    cfg_data=cfg_route_only,
                    env_cfg=env_cfg,
                    resolved=resolved,
                    om_cache_path=self.om_cache_path,
                )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["reply_in_thread"])
            self.assertEqual(out["mode"], "group_bot_topic_reply")
            self.assertIn("--reply-in-thread", out["cmd"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
