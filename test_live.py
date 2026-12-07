"""Opt-in HTTP integration test using a running local ComfyUI and temporary data."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import SAMPLE


@unittest.skipUnless(os.getenv("LUNARIA_LIVE_TEST") == "1", "requires a running local ComfyUI")
class LiveTest(unittest.TestCase):
    def test_character_chat_and_scene(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LUNARIA_DATA=tmp, PYTHONUNBUFFERED="1")
            with subprocess.Popen([sys.executable, "app.py", "--port", "0"], cwd=Path(__file__).parent,
                                  env=env, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    base = proc.stdout.readline().split()[-1].rstrip("/")
                    def api(path, body=None, method=None):
                        request = Request(base + path, json.dumps(body).encode() if body is not None else None,
                                          {"Content-Type": "application/json"}, method=method)
                        with urlopen(request, timeout=180) as res:
                            return json.load(res)
                    api("/api/settings", {"provider": "comfy", "chat_url": "http://127.0.0.1:8188", "model": "qwen3vl_4b_fp8_scaled.safetensors"}, "PUT")
                    self.assertTrue(api("/api/status")["online"])
                    art = Path(__file__).parent / "static/art/mio.webp"
                    ref = api("/api/references", {"image": base64.b64encode(art.read_bytes()).decode()})["id"]
                    rid = api("/api/rooms", {"profile": {**SAMPLE, "name": "スピカ", "greeting": "", "reference": ref}})["id"]
                    path = "/api/rooms/" + rid
                    def wait_for_result(mid):
                        deadline = time.monotonic() + 900
                        while time.monotonic() < deadline:
                            msgs = api(path)["messages"]
                            entry = next(m for m in msgs if m["id"] == mid)
                            self.assertNotEqual(entry["status"], "failed", entry["detail"])
                            if entry["status"] == "done":
                                return msgs[-1]
                            time.sleep(1)
                        self.fail("ComfyUI timeout")
                    mid = api(path + "/messages", {"kind": "text", "content": "あなたの名前と、今いる場所を教えて。"})["id"]
                    with self.assertRaises(HTTPError) as lock:
                        api(path + "/messages", {"kind": "text", "content": "同時送信"})
                    self.assertEqual(lock.exception.code, 409)
                    lock.exception.close()
                    answer = wait_for_result(mid)["content"]
                    before = api(path)["messages"]
                    ideas = api(path + "/suggestions", {"target": "lead"})["suggestions"]
                    self.assertEqual(len(set(ideas)), 3)
                    self.assertEqual(api(path)["messages"], before)
                    print("返信候補:", ideas, flush=True)
                    print("会話:", answer, flush=True)
                    self.assertIn("スピカ", answer)
                    mid = api(path + "/messages", {"kind": "request", "content": "星図師が望遠鏡で木星を見ている場面", "size": "wide"})["id"]
                    result = wait_for_result(mid)
                    self.assertEqual(result["kind"], "image")
                    self.assertEqual(result["meta"]["references"], [["スピカ", ref]])
                    self.assertIn("<Picture 1>", result["meta"]["prompt"])
                    item, = api("/api/gallery")
                    with urlopen(base + item["url"]) as response:
                        png = response.read()
                    self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                    self.assertEqual(int.from_bytes(png[16:20], "big"), 1216)
                    self.assertEqual(int.from_bytes(png[20:24], "big"), 832)
                    print("生成画像:", len(png), "bytes /", item["prompt"], flush=True)
                finally:
                    proc.terminate()


if __name__ == "__main__":
    unittest.main()
