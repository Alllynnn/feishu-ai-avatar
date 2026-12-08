#!/usr/bin/env python3
"""Unit & regression tests for multimodal (audio/image/video) decision gate & daemon batching."""

from __future__ import annotations

import base64
import io
import json
import shutil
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

try:
    from PIL import Image, ImageDraw
except Exception:
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]


def _make_fake_urlopen(action: str, category: str, confidence: float, captured: list):
    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        captured.append(body)
        payload = json.dumps(
            {
                "answers": {
                    "action": {"choice": action, "confidence": confidence},
                    "category": {"choice": category, "confidence": 0.96},
                }
            }
        ).encode("utf-8")
        cm = mock.MagicMock()
        cm.__enter__.return_value.read.return_value = payload
        cm.__exit__.return_value = False
        return cm

    return _fake_urlopen


class TestMultimodalDecisionGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-mm-gate-"))
        self.db_path = self.tmp / "messages.db"
        self.log_path = self.tmp / "gate.log"
        self.cfg_path = self.tmp / "config.json"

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
                content TEXT,
                content_data TEXT
            )
            """
        )
        con.commit()
        con.close()

        self.cfg_data = {
            "listener": {"mention_names": ["Owner"]},
            "decision_gate": {
                "enabled": True,
                "base_url": "https://example.invalid/v1",
                "model": "gemini-decision-1",
                "timeout_secs": 15.0,
                "log_file": str(self.log_path),
                "multimodal": {
                    "enabled": True,
                    "modalities": ["audio", "image", "video"],
                    "max_files": 2,
                    "download_timeout_secs": 8.0,
                    "transcode_timeout_secs": 8.0,
                    "image_max_edge": 1024,
                    "image_jpeg_quality": 82,
                    "image_max_raw_bytes": 15728640,
                    "audio_max_raw_bytes": 5242880,
                    "audio_max_duration_secs": 180,
                    "video_max_raw_bytes": 10485760,
                    "video_max_duration_secs": 30,
                    "video_max_edge": 640,
                    "video_fps": 1,
                    "max_inline_payload_bytes": 2097152,
                    "gate_p2p_media_with_multimodal": True,
                    "gate_group_mention_media_with_multimodal": False,
                },
            },
            "chat_thread_bindings": {},
            "project_routes": [{"title": "desktop-app"}],
        }
        self.cfg_path.write_text(json.dumps(self.cfg_data, ensure_ascii=False), encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _require_pil(self) -> None:
        if Image is None:
            self.skipTest("Pillow (PIL) is not installed")

    def _require_ffmpeg(self) -> None:
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is not installed")

    def _make_png(self, name: str, size=(1600, 900), mode="RGBA") -> Path:
        self._require_pil()
        p = self.tmp / name
        im = Image.new(mode, size, (200, 30, 30, 255) if mode == "RGBA" else (200, 30, 30))
        d = ImageDraw.Draw(im)
        d.text((40, 40), "HTTP 500 ERROR", fill=(255, 255, 255))
        im.save(p, format="PNG")
        return p

    def _make_wav(self, name: str, duration_secs: float = 2.0) -> Path:
        self._require_ffmpeg()
        p = self.tmp / name
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={duration_secs}",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(p),
            ],
            check=True,
        )
        return p

    def _make_ogg(self, name: str, duration_secs: float = 2.0) -> Path:
        wav = self._make_wav(f"_{name}.wav", duration_secs=duration_secs)
        p = self.tmp / name
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-c:a", "libopus", "-b:a", "24k", str(p)],
            check=True,
        )
        return p

    def _make_mp4(self, name: str, with_audio: bool = True, duration_secs: float = 3.0) -> Path:
        self._require_ffmpeg()
        p = self.tmp / name
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=blue:s=1280x720:d={duration_secs}",
        ]
        if with_audio:
            cmd += ["-f", "lavfi", "-i", f"sine=frequency=520:duration={duration_secs}"]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "10"]
        if with_audio:
            cmd += ["-c:a", "aac", "-shortest"]
        cmd.append(str(p))
        subprocess.run(cmd, check=True)
        return p

    def test_image_encoding_resize_and_rgba(self) -> None:
        png = self._make_png("big_rgba.png", size=(2048, 1024), mode="RGBA")
        mm_cfg = decision_gate._get_multimodal_cfg(self.cfg_data["decision_gate"])
        part, nbytes, status = decision_gate._encode_image_part(png, "image/png", mm_cfg)
        self.assertIsNotNone(part)
        self.assertEqual(status, "ok")
        self.assertEqual(part["type"], "image")
        self.assertEqual(part["mime_type"], "image/jpeg")
        self.assertGreater(nbytes, 0)
        decoded = base64.b64decode(part["data"])

        with Image.open(io.BytesIO(decoded)) as out_im:
            self.assertLessEqual(max(out_im.size), 1024)
            self.assertEqual(out_im.mode, "RGB")

    def test_audio_encoding_ogg_fastpath_and_wav_transcode(self) -> None:
        mm_cfg = decision_gate._get_multimodal_cfg(self.cfg_data["decision_gate"])
        ogg = self._make_ogg("voice.ogg", duration_secs=2.0)
        part_ogg, nbytes_ogg, st_ogg = decision_gate._encode_audio_part(ogg, "application/octet-stream", mm_cfg, self.tmp)
        self.assertIsNotNone(part_ogg)
        self.assertEqual(st_ogg, "ok_ogg")
        self.assertEqual(part_ogg["type"], "audio")
        self.assertEqual(part_ogg["mime_type"], "audio/ogg")
        self.assertGreater(nbytes_ogg, 0)

        wav = self._make_wav("voice.wav", duration_secs=2.0)
        part_wav, nbytes_wav, st_wav = decision_gate._encode_audio_part(wav, "audio/wav", mm_cfg, self.tmp)
        self.assertIsNotNone(part_wav)
        self.assertEqual(st_wav, "ok_transcoded_mp3")
        self.assertEqual(part_wav["mime_type"], "audio/mpeg")
        self.assertGreater(nbytes_wav, 0)

        # Over duration rejected
        short_mm = dict(mm_cfg, audio_max_duration_secs=1.0)
        part_over, _, st_over = decision_gate._encode_audio_part(ogg, "audio/ogg", short_mm, self.tmp)
        self.assertIsNone(part_over)
        self.assertIn("audio_over_duration", st_over)

    def test_video_encoding_transcode_with_and_without_audio(self) -> None:
        mm_cfg = decision_gate._get_multimodal_cfg(self.cfg_data["decision_gate"])
        for label, with_audio in (("av.mp4", True), ("silent.mp4", False)):
            mp4 = self._make_mp4(label, with_audio=with_audio, duration_secs=3.0)
            part, nbytes, status = decision_gate._encode_video_part(mp4, "video/mp4", mm_cfg, self.tmp)
            self.assertIsNotNone(part, f"failed for {label}: {status}")
            self.assertEqual(status, "ok_transcoded_mp4")
            self.assertEqual(part["type"], "video")
            self.assertEqual(part["mime_type"], "video/mp4")
            self.assertGreater(nbytes, 0)

    def test_p2p_multimodal_routing_and_file_safety(self) -> None:
        now_ts = int(time.time())
        p2p_chat = "1000000000000005001"
        sample_img = self._make_png("shot.png", size=(800, 600), mode="RGB")
        sample_ogg = self._make_ogg("voice_note.ogg", duration_secs=2.0)
        sample_mp4 = self._make_mp4("rec.mp4", with_audio=True, duration_secs=3.0)

        # 1. P2P IMAGE casual photo -> multimodal IGNORE (not blind Layer 1E WAKE)
        captured = []
        row_img = {
            "id": 101,
            "msg_id": "m_img_1",
            "chat_id": p2p_chat,
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 5,
            "msg_type_name": "IMAGE",
            "content": "[图片] imageKey=img_1",
            "create_time": now_ts,
        }
        with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}), mock.patch.object(
            decision_gate,
            "_download_media_for_gate",
            return_value=([{"path": str(sample_img), "content_type": "image/png", "bytes": sample_img.stat().st_size}], "ok"),
        ), mock.patch("urllib.request.urlopen", _make_fake_urlopen("IGNORE", "offline_personal", 0.96, captured)):
            dec = decision_gate.evaluate_row(row_img, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "IGNORE")
        self.assertEqual(dec["layer"], "llm")
        self.assertTrue(dec["multimodal"]["ok"])
        self.assertEqual(dec["multimodal"]["modality"], "image")
        self.assertIsInstance(captured[0]["input"], list)
        self.assertEqual(captured[0]["input"][1]["type"], "image")

        # 2. P2P AUDIO voice work report -> multimodal WAKE
        captured.clear()
        row_audio = {
            "id": 102,
            "msg_id": "m_aud_1",
            "chat_id": p2p_chat,
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 7,
            "msg_type_name": "AUDIO",
            "content": "[语音] 时长5.2s, key=aud_1",
            "create_time": now_ts,
        }
        with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}), mock.patch.object(
            decision_gate,
            "_download_media_for_gate",
            return_value=([{"path": str(sample_ogg), "content_type": "audio/ogg", "bytes": sample_ogg.stat().st_size}], "ok"),
        ), mock.patch("urllib.request.urlopen", _make_fake_urlopen("WAKE", "work_issue", 0.99, captured)):
            dec = decision_gate.evaluate_row(row_audio, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["layer"], "llm")
        self.assertEqual(dec["multimodal"]["modality"], "audio")
        self.assertEqual(captured[0]["input"][1]["type"], "audio")
        self.assertEqual(captured[0]["input"][1]["mime_type"], "audio/ogg")

        # 3. P2P MEDIA short video (within 30s & 10MB) -> multimodal video evaluation
        captured.clear()
        row_vid = {
            "id": 103,
            "msg_id": "m_vid_1",
            "chat_id": p2p_chat,
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 15,
            "msg_type_name": "MEDIA",
            "content": "[视频] rec.mp4 (时长10.0s, 2376469字节, key=v1)",
            "create_time": now_ts,
        }
        with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}), mock.patch.object(
            decision_gate,
            "_download_media_for_gate",
            return_value=([{"path": str(sample_mp4), "content_type": "video/mp4", "bytes": sample_mp4.stat().st_size}], "ok"),
        ), mock.patch("urllib.request.urlopen", _make_fake_urlopen("WAKE", "work_issue", 0.99, captured)):
            dec = decision_gate.evaluate_row(row_vid, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["layer"], "llm")
        self.assertEqual(dec["multimodal"]["modality"], "video")
        self.assertEqual(captured[0]["input"][1]["type"], "video")
        self.assertEqual(captured[0]["input"][1]["mime_type"], "video/mp4")

        # 4. P2P MEDIA oversized/long video (>30s or >10MB) -> skipped BEFORE download, fail-open WAKE
        dl_spy = mock.Mock()
        row_big_vid = {
            "id": 104,
            "msg_id": "m_vid_big",
            "chat_id": p2p_chat,
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 15,
            "msg_type_name": "MEDIA",
            "content": "[视频] long_demo.mp4 (时长65.0s, 18000000字节, key=v2)",
            "create_time": now_ts,
        }
        with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}), mock.patch.object(
            decision_gate, "_download_media_for_gate", dl_spy
        ):
            dec = decision_gate.evaluate_row(row_big_vid, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["layer"], "fail_open")
        self.assertEqual(dec["category"], "multimodal_fallback_video")
        self.assertEqual(dl_spy.call_count, 0)

        # 5. P2P FILE (.mp3 deliverable stem / .log) & POST with [文件] -> stay Layer 1E WAKE (0ms, no download)
        for row_f in (
            {
                "id": 105,
                "msg_id": "m_f1",
                "chat_id": p2p_chat,
                "chat_name": "Bob",
                "chat_type": 1,
                "sender_id": "u2",
                "sender_name": "Bob",
                "msg_type": 3,
                "msg_type_name": "FILE",
                "content": "[文件] sample_drum_stem.mp3 (application/octet-stream, 195022字节, key=f1)",
                "create_time": now_ts,
            },
            {
                "id": 106,
                "msg_id": "m_p_file",
                "chat_id": p2p_chat,
                "chat_name": "Alice",
                "chat_type": 1,
                "sender_id": "u2",
                "sender_name": "Alice",
                "msg_type": 2,
                "msg_type_name": "POST",
                "content": "[富文本] \n[图片][文件] 报错日志",
                "create_time": now_ts,
            },
        ):
            with mock.patch.object(decision_gate, "_download_media_for_gate", dl_spy):
                dec = decision_gate.evaluate_row(row_f, self.db_path, config_path=self.cfg_path)
            self.assertEqual(dec["action"], "WAKE")
            self.assertEqual(dec["layer"], "rule")
            self.assertEqual(dec["category"], "p2p_media_attachment")
            self.assertEqual(dl_spy.call_count, 0)

    def test_multimodal_fail_open_on_download_failure_and_low_conf_ignore(self) -> None:
        now_ts = int(time.time())
        p2p_chat = "1000000000000005001"
        sample_img = self._make_png("ambig.png", size=(640, 480), mode="RGB")

        row_aud = {
            "id": 201,
            "msg_id": "m_aud_fail",
            "chat_id": p2p_chat,
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 7,
            "msg_type_name": "AUDIO",
            "content": "[语音] 时长8.0s, key=aud_fail",
            "create_time": now_ts,
        }
        llm_spy = mock.Mock()
        with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}), mock.patch.object(
            decision_gate, "_download_media_for_gate", return_value=([], "download_timeout")
        ), mock.patch.object(decision_gate, "_call_decision_model", llm_spy):
            dec = decision_gate.evaluate_row(row_aud, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["layer"], "fail_open")
        self.assertEqual(dec["category"], "multimodal_fallback_audio")
        self.assertEqual(llm_spy.call_count, 0)

        # Multimodal IGNORE with confidence < 0.70 must fail-open to WAKE
        captured = []
        row_img = {
            "id": 202,
            "msg_id": "m_img_low",
            "chat_id": p2p_chat,
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 5,
            "msg_type_name": "IMAGE",
            "content": "[图片] key=img_low",
            "create_time": now_ts,
        }
        with mock.patch.dict(decision_gate.os.environ, {"GATE_API_KEY": "test-key"}), mock.patch.object(
            decision_gate,
            "_download_media_for_gate",
            return_value=([{"path": str(sample_img), "content_type": "image/png", "bytes": sample_img.stat().st_size}], "ok"),
        ), mock.patch("urllib.request.urlopen", _make_fake_urlopen("IGNORE", "banter", 0.62, captured)):
            dec = decision_gate.evaluate_row(row_img, self.db_path, config_path=self.cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertIn("decisions[mm]_low_conf_wake", dec["reason"])

    def test_p2p_audio_fails_open_when_multimodal_disabled(self) -> None:
        disabled_cfg_path = self.tmp / "disabled.json"
        cfg_off = json.loads(json.dumps(self.cfg_data))
        cfg_off["decision_gate"]["multimodal"]["enabled"] = False
        disabled_cfg_path.write_text(json.dumps(cfg_off, ensure_ascii=False), encoding="utf-8")

        row_aud = {
            "id": 301,
            "msg_id": "m_aud_off",
            "chat_id": "1000000000000005001",
            "chat_name": "Alice",
            "chat_type": 1,
            "sender_id": "u1",
            "sender_name": "Alice",
            "msg_type": 7,
            "msg_type_name": "AUDIO",
            "content": "[语音] 时长6.0s, key=aud_off",
            "create_time": int(time.time()),
        }
        llm_spy = mock.Mock()
        with mock.patch.object(decision_gate, "_call_decision_model", llm_spy):
            dec = decision_gate.evaluate_row(row_aud, self.db_path, config_path=disabled_cfg_path)
        self.assertEqual(dec["action"], "WAKE")
        self.assertEqual(dec["layer"], "rule")
        self.assertEqual(dec["category"], "p2p_audio_fallback")
        self.assertEqual(llm_spy.call_count, 0)

    def test_daemon_batch_eval_order_and_serialization(self) -> None:
        rows = [
            {
                "id": i,
                "msg_id": f"m_{i}",
                "chat_id": "c1",
                "chat_name": "TestUser",
                "chat_type": 1,
                "sender_id": "u1",
                "sender_name": "TestUser",
                "direction": "in",
                "msg_type": 5,
                "msg_type_name": "IMAGE",
                "root_id": "",
                "parent_id": "",
                "scope": "chat",
                "position": i,
                "anchor": "",
                "create_time": int(time.time()),
                "content": f"[图片] img_{i}",
            }
            for i in (1, 2, 3)
        ]

        def fake_eval(r, db_path, config_path=None, env_path=None, larkx_cfg=None):
            if r["id"] == 2:
                raise RuntimeError("boom")
            time.sleep(0.05 if r["id"] == 1 else 0.01)
            return {
                "action": "WAKE",
                "layer": "llm",
                "category": "work_issue",
                "route_hint": "",
                "reason": "decisions[mm]:work_issue(0.99,1200ms)",
                "multimodal": {
                    "ok": True,
                    "modality": "image",
                    "files": 1,
                    "prep_ms": 400,
                    "payload_bytes": 12345,
                    "reason": "ok",
                },
            }

        fake_cfg = mock.Mock(db_path=self.db_path)
        with mock.patch.object(decision_gate, "evaluate_row", side_effect=fake_eval):
            results = feishu_inbox_daemon._evaluate_inbound_rows_batch(
                rows, cfg=fake_cfg, gate_cfg_path=self.cfg_path, gate_env_path=None, max_workers=3
            )
        self.assertEqual([r["id"] for r, _, _ in results], [1, 2, 3])
        self.assertEqual(results[1][2]["action"], "WAKE")
        self.assertEqual(results[1][2]["category"], "error_fail_open")

        ev0 = feishu_inbox_daemon._serialize_event(results[0][0], results[0][2], self.db_path)
        self.assertEqual(ev0["gate"]["multimodal"]["modality"], "image")
        self.assertEqual(ev0["gate"]["multimodal"]["files"], 1)

    def test_larkx_watch_has_media_post_tags(self) -> None:
        self.assertTrue(larkx_watch.has_media("POST", "[富文本] [图片]"))
        self.assertTrue(larkx_watch.has_media("POST", "[富文本] [视频]"))
        self.assertTrue(larkx_watch.has_media("POST", "[富文本] [文件]"))
        self.assertFalse(larkx_watch.has_media("POST", "[富文本] 纯文字"))


if __name__ == "__main__":
    unittest.main()
