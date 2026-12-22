"""Isolated loopback fixture for transfer_browser.cjs. No real projects or GPUs."""
from pathlib import Path
import json
import sys
import threading
import tempfile
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packaging/windows"), str(ROOT / "tests")]
from test_canvas_transfer import FakeComfy
import canvas_packaged_launcher as launcher
from mobile.server import MobileServer


class TestGPU(FakeComfy):
    def do_GET(self):
        if self.path.startswith("/system_stats"):
            self.reply(200, b'{"devices":[]}')
        else:
            super().do_GET()


class Desktop(launcher.InstalledHandler):
    def log_message(self, *_):
        pass


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    launcher.STATE_DIR = root / "launcher"
    launcher.APP_DIR = ROOT
    gpu = ThreadingHTTPServer(("127.0.0.1", 0), TestGPU)
    gpu.inputs, gpu.heads, gpu.posts, gpu.replies = {}, [], [], []
    gpu.reject_head, gpu.partial, gpu.offsets = False, None, []
    gpu.stalled, gpu.release = threading.Event(), threading.Event()
    base = f"http://127.0.0.1:{gpu.server_port}"
    mobile = MobileServer(0, root / "mobile", base)
    desktop = launcher.InstalledServer(("127.0.0.1", 0), Desktop)
    desktop.sharing.server = mobile
    servers = (mobile, desktop, gpu)
    for server in servers:
        threading.Thread(target=server.serve_forever, args=(.05,), daemon=True).start()
    print(json.dumps(dict(desktop=desktop.server_port, mobile=mobile.server_port, base=base)), flush=True)
    for cmd in sys.stdin:
        if cmd.strip() == "exit":
            break
        if cmd.strip() == "stall":
            gpu.replies.append("stall")
        if cmd.strip() == "fail":
            gpu.replies.append(403)
        print(json.dumps(dict(posts=len(gpu.posts), sizes=[len(data) for data in gpu.inputs.values()])), flush=True)
    for server in servers:
        server.shutdown()
        server.server_close()
