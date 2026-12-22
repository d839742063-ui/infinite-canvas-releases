"""Loopback-only tests for resumable browser uploads to a disposable workspace."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mobile.server import MEDIA_LIMIT, UPLOAD_CHUNK, MobileServer, Workspace


class SharedUploadTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.server = MobileServer(0, self.path, "http://127.0.0.1:8188")
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.parts = [b"x" * UPLOAD_CHUNK, b"second"]
        self.size = sum(map(len, self.parts))
        self.manifest = hashlib.sha256(b"".join(hashlib.sha256(p).digest() for p in self.parts)).hexdigest()
        self.headers = {"X-Canvas-Name": "test.png", "X-Canvas-Client": "1",
                        "X-Canvas-Kind": "image", "Content-Type": "image/png"}

    def request(self, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request("GET" if body is None else "PUT", "/_shared/" + path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def send(self, index=None, key="example", expected=200, **headers):
        payload, part = b"?", "probe"
        if index is not None:
            payload = self.parts[index]
            part = f"{index * UPLOAD_CHUNK}:{hashlib.sha256(payload).hexdigest()}"
        header = f"{self.manifest}:{self.size}:{part}"
        status, result = self.request("uploads/" + key, payload,
                                      {**self.headers, "X-Canvas-Upload": header, **headers})
        self.assertEqual(status, expected, result)
        return json.loads(result)["offset"] if status == 200 else None

    def test_retry_restart_complete_and_reuse(self):
        self.assertEqual(self.send(), 0)
        self.assertEqual(self.send(1), 0)  # No out-of-order appends.
        self.assertEqual(self.send(0), UPLOAD_CHUNK)
        self.assertEqual(self.send(0), UPLOAD_CHUNK)
        self.assertEqual(self.request("assets/example")[0], 404)
        self.server.workspace = Workspace(self.path)
        self.assertEqual(self.send(), UPLOAD_CHUNK)
        self.assertEqual(self.send(1), self.size)
        self.assertEqual(self.send(), self.size)  # Final acknowledgement was lost.
        self.assertEqual(self.send(key="alias"), self.size)
        content = b"".join(self.parts)
        for key in ("example", "alias"):
            self.assertEqual(self.request("assets/" + key), (200, content))
            meta = json.loads((self.path / "assets" / (key + ".json")).read_text(encoding="utf-8"))
            self.assertEqual(meta["sha256"], hashlib.sha256(content).hexdigest())
        self.assertFalse(list((self.path / "incoming").iterdir()))

    @patch("mobile.server.image_preview")
    def test_preview_cache_is_separate_from_original(self, generate):
        original = b"x" * 100000
        generate.return_value = ("image/jpeg", b"small preview")
        path = "assets/test"
        self.assertEqual(self.request(path, original, self.headers)[0], 204)
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        for method in ("HEAD", "GET"):
            conn.request(method, "/_shared/" + path + "?preview=640")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("X-Canvas-Preview"), "640")
            self.assertEqual(response.getheader("Content-Type"), "image/jpeg")
            self.assertEqual(response.read(), b"" if method == "HEAD" else b"small preview")
        self.assertEqual(self.request(path), (200, original))
        self.assertEqual(self.request(path + "?preview=77"), (200, original))
        self.assertEqual(generate.call_count, 1)
        self.assertEqual(self.request(path, b"other" + original, self.headers)[0], 204)
        generate.return_value = None
        self.assertEqual(self.request(path + "?preview=640"), (200, b"other" + original))
        self.assertEqual(generate.call_count, 2)

    @patch("mobile.server.image_preview")
    def test_no_preview_processing_for_missing_small_and_non_images(self, generate):
        self.assertEqual(self.request("assets/missing?preview=640")[0], 404)
        for kind, mime, data in (("image", "image/png", b"small"), ("video", "video/mp4", b"v" * 120000)):
            headers = {**self.headers, "X-Canvas-Kind": kind, "Content-Type": mime}
            self.assertEqual(self.request("assets/test", data, headers)[0], 204)
            self.assertEqual(self.request("assets/test?preview=640"), (200, data))
        generate.assert_not_called()

    def test_corrupt_chunk_or_file_does_not_replace_asset(self):
        self.assertEqual(self.request("assets/example", b"old", self.headers)[0], 204)
        self.send(0, expected=422, **{"X-Canvas-Upload": f"{self.manifest}:{self.size}:0:" + "0" * 64})
        self.assertEqual(self.send(), 0)
        self.send(0)
        self.parts[1] = b"broken"
        self.send(1, expected=422)
        self.assertEqual(self.request("assets/example"), (200, b"old"))
        self.assertEqual(self.send(), 0)

    def test_limits_and_origin_checks(self):
        self.send(expected=403, **{"X-Canvas-Client": "0"})
        self.send(expected=403, Origin="https://invalid.example")
        self.send(expected=415, **{"Content-Type": "text/plain"})
        self.send(expected=400, **{"X-Canvas-Upload": "bad"})
        self.send(expected=404, key="bad.key")
        self.send(expected=413, **{"X-Canvas-Upload": f"{self.manifest}:{MEDIA_LIMIT+1}:probe"})
        size = {**self.headers, "Content-Length": str(UPLOAD_CHUNK + 1)}
        self.assertEqual(self.request("uploads/test", b"", size)[0], 413)
        self.assertFalse(list((self.path / "incoming").iterdir()))

    def test_cleanup_only_expired_parts(self):
        self.send(0)
        partial = next((self.path / "incoming").iterdir())
        os.utime(partial, (1, 1))
        self.send(0, key="recent")
        self.server.workspace = Workspace(self.path)
        self.assertEqual(self.send(), 0)
        self.assertEqual(self.send(key="recent"), UPLOAD_CHUNK)

    def test_comfy_can_reuse_workspace_asset_with_empty_post(self):
        self.send(0)
        self.send(1)
        meta = {"name": "test.png", "key": "f"*32, "asset": "example", "size": self.size,
                "mime": "image/png", "query": "", "subfolder": ""}
        headers = {"X-Comfy-Base": "http://127.0.0.1:8188", "X-Canvas-Client": "1",
                   "X-Canvas-Transfer": "a"*32, "X-Canvas-File": quote(json.dumps(meta))}
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(connection.close)
        with patch.dict("server.TRANSFER_STARTS"), patch("server.TRANSFER_MANAGER.start", return_value={"id": "demo"}) as start:
            connection.request("POST", "/comfy/transfer/start", b"", headers)
            response = connection.getresponse()
            self.assertEqual((response.status, json.loads(response.read())), (200, {"id": "demo"}))
            self.assertEqual(start.call_args.args[1], headers["X-Comfy-Base"])
            self.assertEqual(start.call_args.args[3], self.path / "assets" / "example.bin")
            self.assertEqual(start.call_args.kwargs["ips"], ("127.0.0.1",))
            self.assertFalse(start.call_args.kwargs["cleanup"])


if __name__ == "__main__":
    unittest.main()
