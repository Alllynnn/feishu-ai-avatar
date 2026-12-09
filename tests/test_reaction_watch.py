#!/usr/bin/env python3
"""Unit tests for end-to-end Feishu Reaction (emoji reply) capture, gating, dual-cursor routing, and backfill."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_gate  # noqa: E402
import feishu_inbox_daemon  # noqa: E402
import larkx_watch  # noqa: E402
import router_state  # noqa: E402


def _create_test_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id VARCHAR(32) NOT NULL,
                chat_id VARCHAR(32) NOT NULL,
                chat_name VARCHAR(256),
                chat_type INTEGER,
                scope VARCHAR(8),
                anchor VARCHAR(32),
                root_id VARCHAR(32),
                parent_id VARCHAR(32),
                sender_id VARCHAR(32),
                sender_name VARCHAR(256),
                msg_type INTEGER,
                msg_type_name VARCHAR(32),
                content TEXT,
                content_data TEXT,
                position INTEGER,
                create_time BIGINT,
                direction VARCHAR(4),
                stored_at DATETIME,
                CONSTRAINT uq_msg_chat UNIQUE (msg_id, chat_id)
            );
            CREATE TABLE chats (
                chat_id VARCHAR(32) PRIMARY KEY,
                name VARCHAR(256),
                chat_type INTEGER,
                last_position INTEGER,
                updated_at DATETIME
            );
            CREATE TABLE message_reactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id VARCHAR(32) NOT NULL,
                chat_id VARCHAR(32) DEFAULT '',
                chat_name VARCHAR(256) DEFAULT '',
                chat_type INTEGER DEFAULT 0,
                emoji_type VARCHAR(64) NOT NULL,
                operator_id VARCHAR(32) NOT NULL,
                operator_name VARCHAR(256) DEFAULT '',
                action VARCHAR(16) DEFAULT 'add',
                action_time BIGINT DEFAULT 0,
                nano_time BIGINT DEFAULT 0,
                source VARCHAR(24) DEFAULT 'ws',
                stored_at DATETIME,
                CONSTRAINT uq_reaction_event UNIQUE (msg_id, emoji_type, operator_id, action, nano_time)
            );
            """
        )
        con.commit()
    finally:
        con.close()


class TestReactionWatch(unittest.TestCase):
    def setUp(self) -> None:
        self.my_uid = "1000000000000000001"
        self.bot_uid = "1000000000000000002"
        self.colleague_uid = "1000000000000000003"
        self.owner_dm_chat = "1000000000000000010"
        self.p2p_chat = "1000000000000000011"
        self.product_group_chat = "1000000000000000020"
        self.dev_group_chat = "1000000000000000021"
        self.dedicated_bot_group = "1000000000000000022"
        self.sample_msg_id = "1000000000000009001"

        self.base_cfg = {
            "owner_bot_dm": {"chat_ids": [self.owner_dm_chat]},
            "bot_identity": {
                "bot_name": "AvatarBot",
                "bot_numeric_id": self.bot_uid,
                "mention_names": ["AvatarBot", "AssistantBot"],
                "group_oc_chat_ids": {self.product_group_chat: "oc_test_group_001"},
            },
            "decision_gate": {
                "log_file": str(Path(tempfile.gettempdir()) / "test-reaction-gate.log"),
                "system_ignore_chat_ids": ["9990001"],
                "system_ignore_names": ["飞书团队"],
            },
            "bot_group_routes": [
                {"name": "dedicated_bot_lane", "enabled": True, "chat_id": self.dedicated_bot_group}
            ],
            "reaction_watch": {
                "enabled": True,
                "notify_on_remove": False,
                "owner_bot_dm_approvals_enabled": True,
                "group_only_on_our_messages_or_active_topics": True,
                "max_event_age_secs": 3600,
            },
        }

    def test_gate_p2p_group_owner_approval_and_noise_filters(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "messages.db"
            _create_test_db(db_path)
            con = sqlite3.connect(str(db_path))
            # Insert a group topic where bot previously replied
            con.execute(
                """
                INSERT INTO messages (id, msg_id, chat_id, chat_name, chat_type, scope, anchor, root_id,
                    sender_id, sender_name, msg_type, msg_type_name, content, position, create_time, direction)
                VALUES (10, 'root_1', ?, 'Product Feedback Group', 2, 'topic', 'root_1', 'root_1',
                    '111', 'Alice', 4, 'TEXT', '这个按钮有问题', 10, ?, 'in'),
                       (11, 'bot_rep_1', ?, 'Product Feedback Group', 2, 'topic', 'root_1', 'root_1',
                    ?, 'AvatarBot', 14, 'CARD', '已排查修复', -3, ?, 'in')
                """,
                (self.product_group_chat, int(now) - 100, self.product_group_chat, self.bot_uid, int(now) - 80),
            )
            con.commit()
            con.close()

            def eval_r(**overrides):
                row = {
                    "id": 1,
                    "msg_id": self.sample_msg_id,
                    "chat_id": self.p2p_chat,
                    "chat_name": "Bob",
                    "chat_type": 1,
                    "emoji_type": "DONE",
                    "operator_id": self.colleague_uid,
                    "operator_name": "Bob",
                    "action": "add",
                    "action_time": int(now) - 10,
                    "target_msg_row_id": 9815,
                    "target_sender_id": self.my_uid,
                    "target_sender_name": "Owner",
                    "target_direction": "out",
                    "target_content": "请帮忙开通测试环境账号权限",
                    "root_id": "",
                    "anchor": "",
                    "scope": "chat",
                    "position": 113,
                }
                row.update(overrides)
                return decision_gate.evaluate_reaction_row(
                    row,
                    db_path,
                    cfg=self.base_cfg,
                    my_uid=self.my_uid,
                    ai_sent_ids=set(),
                    now_ts=now,
                )

            # 1. P2P colleague DONE on our message -> WAKE
            d1 = eval_r()
            self.assertEqual(d1["action"], "WAKE")
            self.assertEqual(d1["category"], "p2p_reaction_signal")

            # 2. P2P colleague weak emoji (LAUGH / HEART) -> IGNORE
            self.assertEqual(eval_r(emoji_type="LAUGH")["action"], "IGNORE")
            self.assertEqual(eval_r(emoji_type="HEART")["action"], "IGNORE")

            # 3. P2P colleague reacting to their own message -> IGNORE
            self.assertEqual(
                eval_r(target_direction="in", target_sender_id=self.colleague_uid)["action"],
                "IGNORE",
            )

            # 4. Owner reacting OK to bot DM card -> WAKE (quick approval)
            d_app = eval_r(
                chat_id=self.owner_dm_chat,
                chat_name="AvatarBot",
                operator_id=self.my_uid,
                operator_name="Owner",
                emoji_type="OK",
                target_direction="in",
                target_sender_id=self.bot_uid,
                target_sender_name="AvatarBot",
            )
            self.assertEqual(d_app["action"], "WAKE")
            self.assertEqual(d_app["category"], "owner_reaction_approval")

            # 5. Owner reacting THUMBSUP in regular P2P chat -> IGNORE
            self.assertEqual(
                eval_r(operator_id=self.my_uid, operator_name="Owner", emoji_type="THUMBSUP")["action"],
                "IGNORE",
            )

            # 6. Group unrelated message DONE -> IGNORE
            self.assertEqual(
                eval_r(
                    chat_id=self.dev_group_chat,
                    chat_name="Engineering Group",
                    chat_type=2,
                    target_direction="in",
                    target_sender_id="222",
                    target_sender_name="Charlie",
                )["action"],
                "IGNORE",
            )

            # 7. Group active bot topic message DONE -> WAKE
            d_grp = eval_r(
                msg_id="root_1",
                target_msg_row_id=10,
                chat_id=self.product_group_chat,
                chat_name="Product Feedback Group",
                chat_type=2,
                root_id="root_1",
                anchor="root_1",
                scope="topic",
                target_direction="in",
                target_sender_id="111",
                target_sender_name="Alice",
            )
            self.assertEqual(d_grp["action"], "WAKE")
            self.assertEqual(d_grp["category"], "group_reaction_signal")

            # 8. Remove action, stale reaction, bot self, system chat, dedicated bot route -> IGNORE
            self.assertEqual(eval_r(action="remove")["action"], "IGNORE")
            self.assertEqual(eval_r(action_time=int(now) - 7200)["action"], "IGNORE")
            self.assertEqual(eval_r(operator_id=self.bot_uid, operator_name="AvatarBot")["action"], "IGNORE")
            self.assertEqual(eval_r(chat_id="9990001", chat_name="飞书团队")["action"], "IGNORE")
            self.assertEqual(eval_r(chat_id=self.dedicated_bot_group, chat_type=2)["action"], "IGNORE")

    def test_live_chat_guard_allows_owner_prior_msg_blocks_owner_subsequent_msg(self) -> None:
        env_cfg = mock.MagicMock()
        ev = {
            "event_kind": "reaction",
            "id": 0,
            "reaction_id": 5,
            "msg_id": self.sample_msg_id,
            "target_msg_row_id": 9815,
            "chat_id": self.p2p_chat,
            "chat_type": "P2P",
            "direction": "in",
            "reaction": {"action_time": 1796706724},
            "gate": {"category": "p2p_reaction_signal"},
        }

        # Owner sent the original message 46s BEFORE reaction -> must NOT block!
        with mock.patch.object(
            larkx_watch,
            "_check_owner_live_chat_guard",
            return_value={
                "blocked": True,
                "reason": "owner_recent_msg",
                "owner_messages": [{"id": 9815, "create_time": 1796706678, "reason": "owner_recent_msg"}],
            },
        ):
            res = router_state.check_event_live_chat_guard(env_cfg, ev)
            self.assertFalse(res["blocked"])
            self.assertEqual(res.get("bypassed_for"), "reaction_owner_prior_only")

        # Owner stepped in 30s AFTER reaction -> MUST block!
        with mock.patch.object(
            larkx_watch,
            "_check_owner_live_chat_guard",
            return_value={
                "blocked": True,
                "reason": "owner_replied_after",
                "owner_messages": [{"id": 9820, "create_time": 1796706754, "reason": "owner_replied_after"}],
            },
        ):
            res2 = router_state.check_event_live_chat_guard(env_cfg, ev)
            self.assertTrue(res2["blocked"])

        # Owner quick approval reaction -> NEVER blocked
        ev_app = dict(ev, direction="out", gate={"category": "owner_reaction_approval"})
        res3 = router_state.check_event_live_chat_guard(env_cfg, ev_app)
        self.assertFalse(res3["blocked"])

    def test_dual_cursor_wakeup_pull_and_backward_compatible_ack(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            queue_path = td_path / "inbox-queue.jsonl"
            proc_path = td_path / "processed_cursor.json"
            push_path = td_path / "lane-push-state.json"
            wh_path = td_path / "webhook.json"
            cfg_path = td_path / "config.json"

            proc_path.write_text(json.dumps({"last_processed_id": 9823}), encoding="utf-8")
            wh_path.write_text(json.dumps({"webhook_url": "http://127.0.0.1:9/hook", "secret": "s"}), encoding="utf-8")
            cfg_path.write_text(
                json.dumps(
                    {
                        "direct_webhook_routes": [
                            {
                                "name": "test_lane",
                                "enabled": True,
                                "chat_ids": [self.p2p_chat],
                                "queue_file": str(queue_path),
                                "processed_cursor_file": str(proc_path),
                                "webhook_config_file": str(wh_path),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # Enqueue reaction #1 (no new message beyond 9823)
            ev1 = {
                "event_kind": "reaction",
                "id": 0,
                "reaction_id": 1,
                "msg_id": self.sample_msg_id,
                "target_msg_row_id": 9815,
                "time": "2026-12-07 21:12:04",
                "chat_id": self.p2p_chat,
                "chat_name": "Bob",
                "chat_type": "P2P",
                "sender_id": self.colleague_uid,
                "sender_name": "Bob",
                "direction": "in",
                "msg_type": "REACTION",
                "content": "[表情回复 DONE] Bob 对消息贴了表情 DONE",
                "reaction": {"reaction_id": 1, "emoji_type": "DONE", "action_time": 1796706724},
                "gate": {"category": "p2p_reaction_signal"},
            }
            feishu_inbox_daemon._append_queue(queue_path, {"events": [ev1]})

            # Verify instant_ack is always skipped for reaction events
            self.assertFalse(
                feishu_inbox_daemon._maybe_dispatch_instant_ack({"instant_ack": {"enabled": True}}, ev1)
            )

            # Verify 3-cursor wakes up on reaction-only update
            lanes = {
                "test_lane": {
                    "name": "test_lane",
                    "webhook_kind": "test_events",
                    "webhook_config_file": wh_path,
                    "queue_file": queue_path,
                    "processed_cursor_file": proc_path,
                    "fallback_cooldown_secs": 120.0,
                }
            }
            push_state = {
                "test_lane": {
                    "latest_queued_id": 9823,
                    "last_pushed_id": 9823,
                    "latest_queued_reaction_id": 1,
                    "last_pushed_reaction_id": 0,
                    "last_push_ts": 0.0,
                }
            }
            delivered = []
            with mock.patch.object(
                feishu_inbox_daemon,
                "_post_webhook",
                side_effect=lambda cfg, payload: (delivered.append(payload) or True, 200, "ok"),
            ):
                feishu_inbox_daemon._flush_lane_wakeups(lanes, push_state, push_path, now=1000.0)
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0]["latest_queued_reaction_id"], 1)
            self.assertEqual(push_state["test_lane"]["last_pushed_reaction_id"], 1)

            # Pull via router_state (mock _enrich_events to avoid touching real DB)
            with mock.patch.object(router_state, "_enrich_events", side_effect=lambda evs, cfg: evs):
                buf = []
                with mock.patch("builtins.print", side_effect=lambda s: buf.append(s)):
                    router_state.cmd_pull(mock.MagicMock(config=str(cfg_path), lane="test_lane"))
                pulled = json.loads("\n".join(buf))
                self.assertEqual(pulled["count"], 1)
                self.assertEqual(pulled["max_event_id"], 9823)
                self.assertEqual(pulled["max_reaction_id"], 1)

                # Another reaction #2 arrives while master is processing #1
                ev2 = dict(ev1, reaction_id=2, reaction={"reaction_id": 2, "emoji_type": "OK", "action_time": 1796706730})
                feishu_inbox_daemon._append_queue(queue_path, {"events": [ev2]})

                # Legacy ack command (only --last-id 9823, NO --last-reaction-id!)
                buf2 = []
                with mock.patch("builtins.print", side_effect=lambda s: buf2.append(s)):
                    router_state.cmd_ack(
                        mock.MagicMock(config=str(cfg_path), lane="test_lane", last_id=9823, last_reaction_id=None)
                    )
                acked = json.loads("\n".join(buf2))
                self.assertEqual(acked["last_processed_id"], 9823)
                self.assertEqual(acked["last_processed_reaction_id"], 1)
                self.assertEqual(acked["remaining_count"], 1)
                self.assertEqual(acked["remaining_events"][0]["reaction_id"], 2)

                # Second legacy ack finishes reaction #2
                buf3 = []
                with mock.patch("builtins.print", side_effect=lambda s: buf3.append(s)):
                    router_state.cmd_ack(
                        mock.MagicMock(config=str(cfg_path), lane="test_lane", last_id=9823, last_reaction_id=None)
                    )
                acked2 = json.loads("\n".join(buf3))
                self.assertEqual(acked2["last_processed_id"], 9823)
                self.assertEqual(acked2["last_processed_reaction_id"], 2)
                self.assertEqual(acked2["remaining_count"], 0)

    def test_query_new_reactions_and_backfill_runner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "messages.db"
            _create_test_db(db_path)
            con = sqlite3.connect(str(db_path))
            con.execute(
                """
                INSERT INTO messages (id, msg_id, chat_id, chat_name, chat_type, scope, anchor, root_id,
                    sender_id, sender_name, msg_type, msg_type_name, content, position, create_time, direction)
                VALUES (9815, ?, ?, 'Bob', 1, 'chat', '', '',
                    ?, 'Owner', 4, 'TEXT', '请帮忙开通测试环境权限', 113, 1796706678, 'out')
                """,
                (self.sample_msg_id, self.p2p_chat, self.my_uid),
            )
            con.execute(
                """
                INSERT INTO message_reactions (id, msg_id, chat_id, chat_name, chat_type, emoji_type,
                    operator_id, operator_name, action, action_time, nano_time, source)
                VALUES (1, ?, ?, 'Bob', 1, 'DONE',
                    ?, 'Bob', 'add', 1796706724, 1796706724650824228, 'ws')
                """,
                (self.sample_msg_id, self.p2p_chat, self.colleague_uid),
            )
            con.commit()
            con.close()

            rows, max_id = feishu_inbox_daemon._query_new_reactions(db_path, 0)
            self.assertEqual(max_id, 1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["target_msg_row_id"], 9815)
            self.assertIn("测试环境权限", rows[0]["target_content"])

            ev = feishu_inbox_daemon._serialize_reaction_event(
                rows[0],
                {"layer": "reaction_rule", "category": "p2p_reaction_signal", "reason": "ok"},
                my_uid=self.my_uid,
            )
            self.assertEqual(ev["event_kind"], "reaction")
            self.assertEqual(ev["reaction_id"], 1)
            self.assertEqual(ev["reaction"]["emoji_type"], "DONE")
            self.assertIn("DONE", ev["content"])

            # Backfill runner success + rate-limit backoff
            logs = []
            calls = [
                {"ok": True, "checked_messages": 10, "fetched_reactions": 2, "inserted": 1},
                {"ok": False, "rate_limited": True, "error": "429"},
            ]
            runner = feishu_inbox_daemon.ReactionBackfillRunner(
                sync_fn=lambda *a, **kw: calls.pop(0),
                log_fn=logs.append,
            )
            env_cfg = mock.MagicMock(db_path=db_path)
            self.assertTrue(runner.maybe_trigger(time.time(), env_cfg, self.base_cfg, force=True, synchronous=True))
            self.assertEqual(runner.consecutive_errors, 0)
            self.assertTrue(any("REACTION_BACKFILL_OK" in x for x in logs))
            self.assertTrue(runner.maybe_trigger(time.time(), env_cfg, self.base_cfg, force=True, synchronous=True))
            self.assertEqual(runner.consecutive_errors, 1)
            self.assertTrue(any("REACTION_BACKFILL_FAILED" in x for x in logs))

    def test_larkx_protobuf_decode_and_storage_dedup(self) -> None:
        cfg = larkx_watch.EnvConfig()
        venv_py = cfg.larkx_dir / ".venv" / "bin" / "python"
        if not venv_py.is_file():
            self.skipTest("Optional local LarkAgentX venv not installed")
        script = r"""
import tempfile
from pathlib import Path
from larkx.proto import decoders, lark_all_pb2 as L
from larkx.storage import Storage

# 1. cmd=27 PushReactions decode
pr = L.reactions.PushReactions()
mr = pr.messageReactions.add()
mr.messageId = '1000000000000009001'
mr.updateTime = 1796706724
mr.nanoUpdateTime = 1796706724650824228
r = mr.reactions.add()
r.type = 'DONE'
r.count = 1
r.userIds.append('1000000000000000003')
r.udpateTimes['1000000000000000003'] = 1796706724
r.nanoUpdateTimes['1000000000000000003'] = 1796706724650824228

evs27 = decoders.decode_reaction_packet({'cmd': 27, 'payload': pr.SerializeToString()})
assert len(evs27) == 1, evs27
assert evs27[0]['msg_id'] == '1000000000000009001'
assert evs27[0]['emoji_type'] == 'DONE'
assert evs27[0]['operator_id'] == '1000000000000000003'
assert evs27[0]['action'] == 'add'
assert evs27[0]['nano_time'] == 1796706724650824228

# 2. cmd=137 PushReactionStatus decode (add + cancel)
prs = L.reactions.PushReactionStatus()
st1 = prs.userReactionStatus.add()
st1.userId = '1000000000000000003'
st1.messageId = '1000000000000009001'
st1.reactionType = 'DONE'
st1.isCancelled = False
st1.nanoUpdateTime = 1796706724650824999
st2 = prs.userReactionStatus.add()
st2.userId = '1000000000000000003'
st2.messageId = '1000000000000009001'
st2.reactionType = 'DONE'
st2.isCancelled = True
st2.nanoUpdateTime = 1796706799000000000

evs137 = decoders.decode_reaction_packet({'cmd': 137, 'payload': prs.SerializeToString()})
assert len(evs137) == 2, evs137
assert evs137[0]['action'] == 'add'
assert evs137[1]['action'] == 'remove'

# 3. Storage idempotent dedup across cmd=27, backfill, and cmd=137 within 2s
with tempfile.TemporaryDirectory() as td:
    st = Storage(url=f'sqlite:///{Path(td) / "test.db"}')
    assert st.save_reaction(evs27[0], chat_id='c1', chat_name='Bob', chat_type=1, operator_name='Bob', source='ws') is True
    assert st.save_reaction(evs27[0], chat_id='c1', chat_name='Bob', chat_type=1, operator_name='Bob', source='backfill') is False
    assert st.save_reaction(evs137[0], chat_id='c1', chat_name='Bob', chat_type=1, operator_name='Bob', source='ws') is False
    assert st.save_reaction(evs137[1], chat_id='c1', chat_name='Bob', chat_type=1, operator_name='Bob', source='ws') is True
print('LARKX_PROTO_STORAGE_OK')
"""
        proc = subprocess.run(
            [str(venv_py), "-c", script],
            cwd=str(cfg.larkx_dir),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("LARKX_PROTO_STORAGE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
