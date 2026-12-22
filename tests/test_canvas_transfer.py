"""Local-only integration tests for canvas_transfer. No ComfyUI installation required."""

import email.parser
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from canvas_transfer import TransferManager


class FakeComfy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, data=b"", size=None):
        self.send_response(code)
        self.send_header("Content-Length", str(len(data) if size is None else size))
        if code == 302:
            self.send_header("Location", "/wrong")
        self.end_headers()
        if data:
            try:
                self.wfile.write(data)
            except OSError:
                pass

    def do_HEAD(self):
        self.server.heads.append(self.path)
        if self.server.reject_head:
            self.reply(405)
            return
        filename = parse_qs(urlsplit(self.path).query)["filename"][0]
        data = self.server.inputs.get(filename)
        if data is None:
            self.reply(404)
        else:
            self.reply(200, size=len(data))

    def do_GET(self):
        filename = parse_qs(urlsplit(self.path).query)["filename"][0]
        data = self.server.inputs.get(filename)
        if not data or self.headers.get("Range") != "bytes=0-0":
            self.reply(400)
            return
        self.send_response(206)
        self.send_header("Content-Length", "1")
        self.send_header("Content-Range", f"bytes 0-0/{len(data)}")
        self.end_headers()
        self.wfile.write(data[:1])

    def do_POST(self):
        self.server.posts.append((self.path, self.headers))
        if self.path.startswith("/prefix/infinite-canvas/input/v1?"):
            self.resume()
            return
        status = self.server.replies.pop(0) if self.server.replies else 200
        if status == "disconnect":
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if status == "partial_ack":
            self.send_response(200)
            self.send_header("Content-Length", "39")
            self.end_headers()
            self.wfile.write(b'{"name":')
            return
        if status == "stall":
            self.server.stalled.set()
            self.server.release.wait(2)
            return
        if status != 200:
            self.reply(status, b"fake echo AUTH_SECRET AUTH_QUERY")
            return
        msg = email.parser.BytesParser().parsebytes(
            b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + data)
        parts = {item.get_param("name", header="Content-Disposition"): item for item in msg.get_payload()}
        filename = parts["image"].get_filename()
        folder = parts["subfolder"].get_payload() if "subfolder" in parts else ""
        self.server.inputs[filename] = parts["image"].get_payload(decode=True)
        self.reply(200, json.dumps({"name": filename, "type": parts["type"].get_payload(),
                                    "subfolder": folder}).encode())

    def resume(self):
        if self.server.partial is None:
            self.reply(404)
            return
        block = self.rfile.read(int(self.headers["Content-Length"]))
        if block:
            offset = int(self.headers["X-Canvas-Offset"])
            self.server.offsets.append(offset)
            if offset != len(self.server.partial):
                self.reply(409)
                return
            self.server.partial.extend(block)
            if len(self.server.offsets) == 1:
                # The first MiB made it to storage but the reply was lost.
                self.connection.shutdown(socket.SHUT_RDWR)
                return
        result = dict(offset=len(self.server.partial))
        if result["offset"] == int(self.headers["X-Canvas-Size"]):
            result.update(name=self.headers["X-Canvas-Name"], sha256=hashlib.sha256(self.server.partial).hexdigest())
        payload = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("X-Canvas-Resume", "1")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeComfy)
        self.server.inputs, self.server.posts, self.server.heads = {}, [], []
        self.server.replies = []
        self.server.reject_head = False
        self.server.partial = None
        self.server.offsets = []
        self.server.stalled = threading.Event()
        self.server.release = threading.Event()
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/prefix"
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "data.bin"
        self.data = bytes(range(256)) * 2400
        self.path.write_bytes(self.data)
        self.manager = TransferManager(idle_timeout=1, retry_delay=.02)

    def tearDown(self):
        self.server.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    def begin(self, **opts):
        args = dict(owner="client", base=self.url, headers={"Authorization": "AUTH_SECRET"},
                    path=self.path, file_name="原始参考图.png", mime="image/png", query="token=AUTH_QUERY")
        args.update(opts)
        return self.manager.start(**args)["id"]

    def finish(self, id, owner="client", expected="done"):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.manager.status(owner, id)
            if status["state"] not in ("running", "retrying"):
                self.assertEqual(expected, status["state"], status)
                self.assertNotIn("AUTH_", str(status))
                return status
            time.sleep(.01)
        self.fail("transfer timed out")

    def test_multipart_upload_and_cache(self):
        first = self.finish(self.begin())
        self.assertEqual(first["loaded"], len(self.data))
        name = first["result"]["name"]
        self.assertIn(hashlib.sha256(self.data).hexdigest(), name)
        self.assertEqual(self.server.inputs[name], self.data)
        self.assertEqual(self.server.posts[0][0], "/prefix/upload/image?token=AUTH_QUERY")
        self.assertEqual(self.server.posts[0][1]["Authorization"], "AUTH_SECRET")
        self.assertTrue(self.finish(self.begin(file_name="new.png"))["cached"])
        self.assertEqual(len(self.server.posts), 1)
        self.assertIn("/prefix/view?", self.server.heads[0])
        self.server.inputs.clear()
        self.assertFalse(self.finish(self.begin())["cached"])
        self.path.write_bytes(b"same name different material")
        self.assertNotEqual(name, self.finish(self.begin())["result"]["name"])
        self.assertEqual(len(self.server.posts), 3)

    def test_isolation(self):
        task = self.begin()
        self.finish(task)
        with self.assertRaises(KeyError):
            self.manager.status("other", task)
        with self.assertRaises(KeyError):
            self.manager.cancel("other", task)
        self.assertFalse(self.finish(self.begin(owner="other"), owner="other")["cached"])
        self.assertFalse(self.finish(self.begin(query="token=other"))["cached"])
        self.assertFalse(self.finish(self.begin(headers={"Authorization": "other"}))["cached"])
        self.assertFalse(self.finish(self.begin(ips=["127.0.0.1"]))["cached"])
        self.assertFalse(self.finish(self.begin(base=self.url + "/v2"))["cached"])
        self.assertFalse(self.server.heads)

    def test_fallback_when_gateway_blocks_head(self):
        self.server.reject_head = True
        self.finish(self.begin())
        self.assertTrue(self.finish(self.begin())["cached"])
        self.assertEqual(len(self.server.posts), 1)

    def test_partial_ack_retries(self):
        self.server.replies = ["partial_ack"]
        self.assertEqual(self.finish(self.begin())["attempt"], 2)

    def test_pinning_and_paint_tags(self):
        service = self.url
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("second DNS lookup")):
            info = self.finish(self.begin(base=service, ips=("127.0.0.1",), subfolder="clipspace",
                                          file_name="mask__ghm-original-green-50-1-0-goohai.png"))
        self.assertTrue(info["result"]["name"].endswith("__ghm-original-green-50-1-0-goohai.png"))
        self.assertEqual(info["result"]["subfolder"], "clipspace")
        self.assertTrue(self.server.posts[0][1]["Host"].startswith("127.0.0.1:"))

    def test_retry_no_progress_and_disconnect(self):
        self.manager = TransferManager(idle_timeout=.25, retry_delay=.02)
        self.server.replies = ["stall", "disconnect", 200]
        info = self.finish(self.begin(cleanup=True))
        self.assertEqual(info["attempt"], 3)
        self.assertEqual(len(self.server.posts), 3)
        self.assertFalse(self.path.exists())

    def test_no_redirect_or_auth_retry(self):
        self.server.replies = [302, 401]
        for code in (302, 401):
            info = self.finish(self.begin(), expected="error")
            self.assertIn(str(code), info["message"])
            self.assertEqual(info["attempt"], 1)
        self.assertEqual(len(self.server.posts), 2)

    def test_dedup_concurrent(self):
        a, b = self.begin(), self.begin()
        self.assertEqual({self.finish(a)["cached"], self.finish(b)["cached"]}, {False, True})
        self.assertEqual(len(self.server.posts), 1)

    def test_cancel_active_request(self):
        self.manager.idle_timeout = 35
        self.server.replies = ["stall"]
        task = self.begin(cleanup=True)
        self.assertTrue(self.server.stalled.wait(3))
        time.sleep(.05)
        self.assertEqual(self.manager.cancel("client", task)["state"], "cancelled")
        self.finish(task, expected="cancelled")
        deadline = time.monotonic() + 1
        while self.path.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(self.server.posts), 1)

    def test_no_direct_remote_transfer_even_with_pinned_ip(self):
        for host in ["100.64.0.1","192.168.0.8","10.0.0.1","studio.example.ts.net","example.org"]:
            with self.assertRaises(ValueError):
                self.begin(base=self.url.replace("127.0.0.1", host), ips=["127.0.0.1"])
        with self.assertRaises(ValueError):
            self.begin(ips=["100.64.0.2"])
        self.assertFalse(self.server.posts)

    def test_invalid_inputs_are_rejected(self):
        for options in ({"ips": []}, {"headers": {"X-Test": "one\r\nInjected: foo"}},
                        {"query": "secret\r\n"}, {"subfolder": "../input"},
                        {"base": "ftp://127.0.0.1"}, {"base": "http://login@127.0.0.1"}):
            with self.assertRaises(ValueError):
                self.begin(**options)
        self.assertFalse(self.server.posts)


if __name__ == "__main__":
    unittest.main()
