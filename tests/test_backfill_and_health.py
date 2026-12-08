#!/usr/bin/env python3
"""Unit tests for incremental backfill sync, listener health auto-recovery, and WS versionPayloads decoding."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_gate  # noqa: E402
import feishu_inbox_daemon  # noqa: E402
import larkx_watch  # noqa: E402


def _make_messages_db(db_path: Path) -> None:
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
            """
        )
        con.commit()
    finally:
        con.close()


class TestBackfillAndHealth(unittest.TestCase):
    def test_listener_health_assessment_states(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            health_path = td_path / "listener_health.json"
            log_path = td_path / "listen.log"

            # 1. Not running
            res = feishu_inbox_daemon._assess_listener_health([], health_path, log_path, now)
            self.assertEqual(res["action"], "start")

            # 2. Agent mode running
            res = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 123, "has_agent": True}], health_path, log_path, now
            )
            self.assertEqual(res["action"], "warn_agent")

            # 3. Healthy heartbeat
            health_path.write_text(
                json.dumps(
                    {
                        "pid": 456,
                        "state": "connected",
                        "updated_at": now - 25,
                        "connected_at": now - 600,
                        "last_heartbeat_ok_ts": now - 25,
                        "last_frame_ts": now - 40,
                    }
                ),
                encoding="utf-8",
            )
            res = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 456, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
            )
            self.assertTrue(res["healthy"])
            self.assertEqual(res["action"], "ok")

            # 4. Stale heartbeat -> restart
            health_path.write_text(
                json.dumps(
                    {
                        "pid": 456,
                        "state": "connected",
                        "updated_at": now - 240,
                        "connected_at": now - 600,
                        "last_heartbeat_ok_ts": now - 240,
                        "last_frame_ts": now - 240,
                    }
                ),
                encoding="utf-8",
            )
            res = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 456, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
            )
            self.assertFalse(res["healthy"])
            self.assertEqual(res["action"], "restart")
            self.assertIn("heartbeat_stale", res["reason"])

            # 5. Startup grace protects fresh process
            res = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 456, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 20,
            )
            self.assertTrue(res["healthy"])
            self.assertEqual(res["reason"], "startup_grace")

            # 6. Recent readonly DB error -> immediate restart even if heartbeat fresh
            health_path.write_text(
                json.dumps(
                    {
                        "pid": 456,
                        "state": "connected",
                        "updated_at": now - 5,
                        "connected_at": now - 600,
                        "last_heartbeat_ok_ts": now - 5,
                        "last_frame_ts": now - 5,
                    }
                ),
                encoding="utf-8",
            )
            ts_str = datetime.fromtimestamp(now - 10).strftime("%Y-%m-%d %H:%M:%S")
            log_path.write_text(
                f"{ts_str}.100 | ERROR | 消息回调异常: attempt to write a readonly database\n",
                encoding="utf-8",
            )
            res = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 456, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
            )
            self.assertEqual(res["action"], "restart")
            self.assertEqual(res["reason"], "readonly_database_handle")

            # 7. Old readonly DB error (>120s ago) -> ignored
            old_ts = datetime.fromtimestamp(now - 500).strftime("%Y-%m-%d %H:%M:%S")
            log_path.write_text(
                f"{old_ts}.100 | ERROR | 消息回调异常: attempt to write a readonly database\n",
                encoding="utf-8",
            )
            res = feishu_inbox_daemon._assess_listener_health(
                [{"pid": 456, "has_agent": False}],
                health_path,
                log_path,
                now,
                listener_seen_since_ts=now - 600,
            )
            self.assertEqual(res["action"], "ok")

    def test_backfill_runner_backoff_and_recovery(self) -> None:
        calls = []
        responses = [
            {"ok": False, "rate_limited": True, "error": "429 Too Many Requests"},
            {"ok": False, "rate_limited": False, "error": "timeout"},
            {"ok": True, "rate_limited": False, "total_inserted": 2, "total_updated": 1, "synced_chats": 1, "api_calls": 2, "details": []},
        ]
        logs = []

        def _fake_sync(_cfg, **kwargs):
            calls.append(kwargs)
            return responses[len(calls) - 1]

        with tempfile.TemporaryDirectory() as td:
            runner = feishu_inbox_daemon.IncrementalBackfillRunner(
                state_file=Path(td) / "bf.json",
                sync_fn=_fake_sync,
                log_fn=logs.append,
            )
            cfg = larkx_watch.EnvConfig()
            gate_cfg = {
                "listener": {
                    "incremental_backfill": {
                        "enabled": True,
                        "interval_secs": 60,
                        "error_backoff_max_secs": 300,
                    },
                    "ignore_chat_ids": ["111"],
                },
                "decision_gate": {"system_ignore_chat_ids": ["222"]},
                "direct_webhook_routes": [{"name": "vip", "enabled": True, "chat_ids": ["333"]}],
                "owner_bot_dm": {"chat_ids": ["444"]},
            }

            # 1st call -> rate_limited -> backoff = 60 * 2^1 = 120s
            t0 = time.time()
            self.assertTrue(runner.maybe_trigger(t0, cfg, gate_cfg, synchronous=True))
            self.assertEqual(runner.consecutive_errors, 1)
            self.assertGreaterEqual(runner.next_run_ts - t0, 115.0)
            self.assertEqual(set(calls[0]["ignore_chat_ids"]), {"111", "222"})
            self.assertEqual(set(calls[0]["priority_chat_ids"]), {"333", "444"})

            # Not yet due
            self.assertFalse(runner.maybe_trigger(t0 + 50, cfg, gate_cfg, synchronous=True))

            # 2nd call (forced) -> error -> backoff = 60 * 2^2 = 240s
            self.assertTrue(runner.maybe_trigger(t0 + 50, cfg, gate_cfg, force=True, synchronous=True))
            self.assertEqual(runner.consecutive_errors, 2)
            self.assertGreaterEqual(runner.next_run_ts - time.time(), 230.0)

            # 3rd call (forced) -> ok -> resets consecutive_errors & logs BACKFILL_OK
            self.assertTrue(runner.maybe_trigger(t0 + 50, cfg, gate_cfg, force=True, synchronous=True))
            self.assertEqual(runner.consecutive_errors, 0)
            self.assertTrue(any("BACKFILL_OK inserted=2 updated=1" in ln for ln in logs))

    def test_backfill_empty_positions_cache_roundtrip_and_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "backfill-state.json"
            now = int(time.time())
            larkx_watch._save_empty_positions_cache(
                sf,
                {"chat1:5": now, "chat2:9": now - 90000},
                max_entries=10,
            )
            loaded = larkx_watch._load_empty_positions_cache(sf, ttl_secs=86400)
            self.assertIn("chat1:5", loaded)
            self.assertNotIn("chat2:9", loaded)

    def test_backfill_dedup_and_history_gate_no_duplicate_wakeup(self) -> None:
        now = int(time.time())
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "messages.db"
            _make_messages_db(db_path)
            con = sqlite3.connect(str(db_path))
            try:
                # Row 1: existing outgoing send with position=0 (already scanned at cursor=1)
                con.execute(
                    "INSERT INTO messages (msg_id, chat_id, chat_name, chat_type, scope, anchor, root_id, parent_id, "
                    "sender_id, sender_name, msg_type, msg_type_name, content, content_data, position, create_time, direction, stored_at) "
                    "VALUES ('m1','c1','Alice',1,'chat','','','','me','我',2,'POST','已发长回复','',0,?,'out',datetime('now'))",
                    (now - 30,),
                )
                con.commit()
                scan_cursor = 1

                # Simulate in-place position update (like backfill updating position=0 -> 267)
                con.execute("UPDATE messages SET position = 267 WHERE msg_id = 'm1' AND chat_id = 'c1'")
                con.commit()

                # Query after scan_cursor -> MUST NOT emit m1 again!
                rows, max_id = larkx_watch._query_new_rows(
                    db_path, scan_cursor, chat_ids=[], direction="in", my_uid="me", inbox=True
                )
                self.assertEqual(rows, [])
                self.assertEqual(max_id, 1)

                # Simulate genuinely missed recent P2P message backfilled -> gets id=2 > scan_cursor
                con.execute(
                    "INSERT INTO messages (msg_id, chat_id, chat_name, chat_type, scope, anchor, root_id, parent_id, "
                    "sender_id, sender_name, msg_type, msg_type_name, content, content_data, position, create_time, direction, stored_at) "
                    "VALUES ('m2','c1','Alice',1,'chat','','','','u2','Alice',5,'IMAGE','[图片] imageKey=img_x (920x559)','',268,?,'in',datetime('now'))",
                    (now - 60,),
                )
                # Simulate old (>1h) backfilled message -> gets id=3, should be IGNORED by Layer 1A-0
                con.execute(
                    "INSERT INTO messages (msg_id, chat_id, chat_name, chat_type, scope, anchor, root_id, parent_id, "
                    "sender_id, sender_name, msg_type, msg_type_name, content, content_data, position, create_time, direction, stored_at) "
                    "VALUES ('m3','c1','Alice',1,'chat','','','','u2','Alice',4,'TEXT','两小时前的老消息','',260,?,'in',datetime('now'))",
                    (now - 7200,),
                )
                con.commit()
            finally:
                con.close()

            rows, max_id = larkx_watch._query_new_rows(
                db_path, scan_cursor, chat_ids=[], direction="in", my_uid="me", inbox=True
            )
            self.assertEqual([r["msg_id"] for r in rows], ["m2", "m3"])
            self.assertEqual(max_id, 3)

            # Old message m3 MUST be ignored by Layer 1A-0
            dec_old = decision_gate.evaluate_row(
                rows[1],
                db_path,
                config_path=Path(td) / "missing.json",
            )
            self.assertEqual(dec_old["action"], "IGNORE")
            self.assertEqual(dec_old["category"], "history_backfill")

    def test_larkx_decoders_version_payloads_and_non_im_frame(self) -> None:
        cfg = larkx_watch.EnvConfig()
        venv_py = cfg.larkx_dir / ".venv" / "bin" / "python"
        if not venv_py.is_file():
            self.skipTest("Optional local LarkAgentX venv not installed")
        code = r"""
import gzip, json
from larkx.proto import decoders, proto_pb2 as P

# 1. Non-IM Frontier frame (service=2, payloadType='json') must NOT raise DecodeError
f_ctrl = P.Frame(seqid=1, logid=1, service=2, method=1, payloadType='json', payload=b'{"ping":1}')
_, pkt_ctrl = decoders.parse_ws_frame(f_ctrl.SerializeToString())
assert pkt_ctrl.get('_non_im_frame') is True, pkt_ctrl

# 2. Packet with empty payload + gzipped versionPayloads -> decoded cleanly!
tc = P.TextContent(text='新版富文本真实内容')
msg = P.entities.Message()
msg.id = '1000000000000000101'
msg.type = 4
msg.fromId = '1000000000000000002'
msg.chatId = '1000000000000000003'
msg.chatType = 1
msg.position = 270
msg.createTime = 1796699000
msg.content = tc.SerializeToString()

pmr_new = P.PushMessagesRequest()
pmr_new.messages[msg.id].CopyFrom(msg)

tc_ph = P.TextContent(text="The current version doesn't support viewing this message.")
msg_ph = P.entities.Message()
msg_ph.CopyFrom(msg)
msg_ph.content = tc_ph.SerializeToString()
pmr_old = P.PushMessagesRequest()
pmr_old.messages[msg.id].CopyFrom(msg_ph)

# Case A: empty base payload, gzipped versionPayloads
pkt_a = P.Packet(sid='s1', cmd=6, payloadType=1)
vp = pkt_a.versionPayloads.add()
vp.versionRange.start = '7.0.0'
vp.versionRange.end = '9.9.9'
vp.payload = gzip.compress(pmr_new.SerializeToString())
frame_a = P.Frame(seqid=2, logid=2, service=1, method=1, payloadType='pb', payload=pkt_a.SerializeToString())
_, parsed_a = decoders.parse_ws_frame(frame_a.SerializeToString())
msgs_a = decoders.decode_push_packet(parsed_a)
assert len(msgs_a) == 1 and msgs_a[0]['content'] == '新版富文本真实内容', msgs_a

# Case B: base payload has placeholder, versionPayloads has real content -> prefers real content
pkt_b = P.Packet(sid='s2', cmd=6, payloadType=1, payload=pmr_old.SerializeToString())
vp_b = pkt_b.versionPayloads.add()
vp_b.versionRange.start = '7.0.0'
vp_b.versionRange.end = '9.9.9'
vp_b.payload = pmr_new.SerializeToString()
frame_b = P.Frame(seqid=3, logid=3, service=1, method=1, payloadType='pb', payload=pkt_b.SerializeToString())
_, parsed_b = decoders.parse_ws_frame(frame_b.SerializeToString())
msgs_b = decoders.decode_push_packet(parsed_b)
assert len(msgs_b) == 1 and msgs_b[0]['content'] == '新版富文本真实内容', msgs_b

# Case C: packet.command (field 11) set when packet.cmd unset
pkt_c = P.Packet(sid='s3', command=6, payloadType=1, payload=pmr_new.SerializeToString())
frame_c = P.Frame(seqid=4, logid=4, service=1, method=1, payloadType='pb', payload=pkt_c.SerializeToString())
_, parsed_c = decoders.parse_ws_frame(frame_c.SerializeToString())
msgs_c = decoders.decode_push_packet(parsed_c)
assert len(msgs_c) == 1 and msgs_c[0]['msg_id'] == msg.id, msgs_c

print(json.dumps({'ok': True}))
"""
        rc, out, err = larkx_watch.run_larkx_py(cfg, code, timeout=20)
        self.assertEqual(rc, 0, msg=f"rc={rc} out={out} err={err}")
        self.assertIn('"ok": true', out.lower())


if __name__ == "__main__":
    unittest.main()
