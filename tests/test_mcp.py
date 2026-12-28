"""Unit tests for Skydyve stdio MCP JSON-RPC 2.0 server."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from skydyve.mcp_server import SKILL_URI, _format_tool_result, run_stdio_server


class TestMCPServer(unittest.TestCase):
    def test_initialize_list_resource_and_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shot_path = Path(tmp) / "shot.png"
            Image.new("RGB", (8, 8), (12, 34, 56)).save(shot_path)

            def fake_dispatch(name: str, args: dict):
                if name == "status":
                    return {"daemon": "running", "ok": True}
                if name == "context":
                    return {"ok": True, "cursor": 3, "target": None, "events": []}
                if name == "snapshot":
                    return {"text": 'window "Demo" [win=w1]\n  button "OK" [ref=e1]'}
                raise ValueError(f"unexpected {name}")

            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": SKILL_URI}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "context", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "snapshot", "arguments": {}}},
            ]
            in_buf = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
            out_buf = io.StringIO()
            run_stdio_server(in_stream=in_buf, out_stream=out_buf, dispatcher=fake_dispatch)

            responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(responses), 7)  # notification produced no reply

            by_id = {r["id"]: r for r in responses}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "skydyve")
            tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
            self.assertIn("snapshot", tool_names)
            self.assertNotIn("screenshot", tool_names)
            self.assertNotIn("screenshot_diff", tool_names)
            self.assertIn("context", tool_names)
            self.assertIn("system", tool_names)
            self.assertIn("run_steps", tool_names)

            self.assertEqual(by_id[3]["result"]["resources"][0]["uri"], SKILL_URI)
            skill_text = by_id[4]["result"]["contents"][0]["text"]
            self.assertIn("MCP First, CLI Fallback", skill_text)
            self.assertIn("Context-First & Background-First Hierarchy", skill_text)
            self.assertIn("actions", tool_names)
            self.assertIn("workspace", tool_names)

            status_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
            self.assertEqual(status_payload["daemon"], "running")

            ctx_payload = json.loads(by_id[6]["result"]["content"][0]["text"])
            self.assertEqual(ctx_payload["cursor"], 3)

            self.assertIn('button "OK" [ref=e1]', by_id[7]["result"]["content"][0]["text"])

            # Any tool result carrying a PNG path must stay text-only (no image blocks)
            img_result = _format_tool_result("status", {"path": str(shot_path)})
            self.assertEqual([c["type"] for c in img_result["content"]], ["text"])

    def test_adaptive_voice_delivery_text_only_vs_audio_capable_mcp(self) -> None:
        from skydyve.mcp_server import handle_message

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "clip.wav"
            wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            seen_args: list[dict] = []

            def fake_dispatch(name: str, args: dict):
                self.assertEqual(name, "voice")
                seen_args.append(dict(args))
                if args.get("preferText"):
                    return {
                        "ok": True,
                        "includeAudio": "auto",
                        "items": [
                            {
                                "id": "v1",
                                "engine": "faster_whisper",
                                "transcript": "hey skydyve status",
                                "audioPath": str(wav_path),
                                "deliveryFormat": "text",
                            }
                        ],
                        "count": 1,
                    }
                return {
                    "ok": True,
                    "includeAudio": "auto",
                    "items": [
                        {
                            "id": "v1",
                            "engine": "faster_whisper",
                            "transcript": "hey skydyve status",
                            "audioPath": str(wav_path),
                            "deliveryFormat": "audio+text",
                        }
                    ],
                    "count": 1,
                }

            # Text-only MCP (2024-11-05): preferText=True, text block only, real transcript.
            resp_text = handle_message(
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "voice", "arguments": {"action": "poll"}}},
                dispatcher=fake_dispatch,
                protocol_version="2024-11-05",
            )
            assert resp_text is not None
            self.assertTrue(seen_args[0]["preferText"])
            self.assertEqual([c["type"] for c in resp_text["result"]["content"]], ["text"])
            payload_text = json.loads(resp_text["result"]["content"][0]["text"])
            self.assertEqual(payload_text["items"][0]["transcript"], "hey skydyve status")
            self.assertEqual(payload_text["items"][0]["deliveryFormat"], "text")

            # Audio-capable MCP (2025-03-26): preferText=False, inline audio/wav + text block.
            resp_audio = handle_message(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "voice", "arguments": {"action": "poll"}}},
                dispatcher=fake_dispatch,
                protocol_version="2025-03-26",
            )
            assert resp_audio is not None
            self.assertFalse(seen_args[1]["preferText"])
            self.assertEqual([c["type"] for c in resp_audio["result"]["content"]], ["audio", "text"])
            self.assertEqual(resp_audio["result"]["content"][0]["mimeType"], "audio/wav")


if __name__ == "__main__":
    unittest.main()
