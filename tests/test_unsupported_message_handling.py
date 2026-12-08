#!/usr/bin/env python3
"""Unit tests for unsupported-version placeholder handling, WS gzip decoding, and gate fallback."""

from __future__ import annotations

import json
import sqlite3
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


class TestUnsupportedMessageHandling(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db_path = self.tmp / "messages.db"
        self.cfg_path = self.tmp / "gate.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "decision_gate": {
                        "log_file": str(self.tmp / "gate.log"),
                    },
                    "chat_thread_bindings": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        con = sqlite3.connect(str(self.db_path))
        con.execute(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                msg_id TEXT,
                chat_id TEXT,
                chat_name TEXT,
                chat_type INTEGER,
                scope TEXT,
                anchor TEXT,
                root_id TEXT,
                parent_id TEXT,
                sender_id TEXT,
                sender_name TEXT,
                msg_type INTEGER,
                msg_type_name TEXT,
                content TEXT,
                content_data TEXT,
                position INTEGER,
                create_time INTEGER,
                direction TEXT,
                stored_at TEXT
            )
            """
        )
        con.commit()
        con.close()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_placeholder_detection_en_and_zh(self) -> None:
        positives = [
            "The current version doesn't support viewing this message.",
            "The current version doesn’t support viewing this message.",
            "The current version does not support viewing this message",
            "[富文本]\nThe current version doesn't support viewing this message.",
            "Please upgrade to the latest version to view this message.",
            "当前版本不支持查看此消息",
            "当前版本暂不支持查看此消息。",
            "该版本不支持查看此消息，请升级最新版本查看",
            "暂不支持查看此消息",
        ]
        for text in positives:
            with self.subTest(positive=text):
                self.assertTrue(decision_gate.is_unsupported_placeholder(text))
                self.assertTrue(larkx_watch.is_unsupported_placeholder(text))

        negatives = [
            "",
            "好的",
            "收到谢谢",
            "刚才报错 The current version doesn't support viewing this message. 怎么修？",
            "为什么飞书提示当前版本不支持查看此消息，帮我排查下",
        ]
        for text in negatives:
            with self.subTest(negative=text):
                self.assertFalse(decision_gate.is_unsupported_placeholder(text))
                self.assertFalse(larkx_watch.is_unsupported_placeholder(text))

    def test_gate_layer1_wakes_placeholder_without_llm(self) -> None:
        now = int(time.time())
        for text in (
            "The current version doesn't support viewing this message.",
            "当前版本不支持查看此消息",
        ):
            row = {
                "id": 9529,
                "msg_id": "1000000000000001001",
                "chat_id": "1000000000000002001",
                "chat_name": "Alice",
                "chat_type": 1,
                "sender_id": "1000000000000003001",
                "sender_name": "Alice",
                "msg_type": 4,
                "msg_type_name": "TEXT",
                "content": text,
                "position": 261,
                "create_time": now,
                "direction": "in",
            }
            with mock.patch.object(decision_gate, "_call_decision_model") as llm_mock:
                dec = decision_gate.evaluate_row(row, self.db_path, config_path=self.cfg_path)
            llm_mock.assert_not_called()
            self.assertEqual(dec["action"], "WAKE")
            self.assertEqual(dec["layer"], "rule")
            self.assertEqual(dec["category"], "unsupported_message_fallback")

    def test_system_bot_placeholder_still_ignored(self) -> None:
        row = {
            "id": 9999,
            "msg_id": "1000000000000001999",
            "chat_id": "1000000000000002999",
            "chat_name": "假勤",
            "chat_type": 1,
            "sender_id": "12345",
            "sender_name": "假勤",
            "msg_type": 4,
            "msg_type_name": "TEXT",
            "content": "The current version doesn't support viewing this message.",
            "create_time": int(time.time()),
            "direction": "in",
        }
        dec = decision_gate.evaluate_row(row, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "IGNORE")
        self.assertEqual(dec["category"], "system_noise")

    def test_daemon_refetch_success_and_failure_fallback(self) -> None:
        cfg = larkx_watch.EnvConfig()
        row = {
            "id": 9529,
            "msg_id": "1000000000000001001",
            "chat_id": "1000000000000002001",
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "1000000000000003001",
            "sender_name": "Alice",
            "msg_type": 4,
            "msg_type_name": "TEXT",
            "content": "The current version doesn't support viewing this message.",
            "position": 261,
            "create_time": int(time.time()),
            "direction": "in",
        }

        with mock.patch.object(
            larkx_watch,
            "refetch_unsupported_message",
            return_value={
                "ok": True,
                "source": "larkx_gateway(7.72.0)",
                "msg_type": 2,
                "msg_type_name": "POST",
                "content": "[富文本]\n真实长消息内容",
            },
        ):
            eff, meta = feishu_inbox_daemon._maybe_refetch_placeholder_row(cfg, row)
        self.assertIsNotNone(meta)
        self.assertTrue(meta["recovered"])
        self.assertEqual(eff["msg_type"], 2)
        self.assertEqual(eff["msg_type_name"], "POST")
        self.assertIn("真实长消息内容", eff["content"])

        with mock.patch.object(
            larkx_watch,
            "refetch_unsupported_message",
            return_value={"ok": False, "error": "network_down"},
        ):
            eff_fail, meta_fail = feishu_inbox_daemon._maybe_refetch_placeholder_row(cfg, row)
        self.assertIsNotNone(meta_fail)
        self.assertFalse(meta_fail["recovered"])
        with mock.patch.object(decision_gate, "_call_decision_model") as llm_mock:
            dec = decision_gate.evaluate_row(eff_fail, self.db_path, config_path=self.cfg_path)
        llm_mock.assert_not_called()
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["category"], "unsupported_message_fallback")


if __name__ == "__main__":
    unittest.main()
