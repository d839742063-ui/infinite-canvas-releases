"""Local workspace + authenticated outbound connection to the domestic hub."""
import json
import threading

from server import local_comfy
from .server import MobileServer, atomic_write, json_bytes
from .relay import Relay


class SharingError(RuntimeError):
    pass


class DesktopSharing:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.device_defaults = (None, "")  # In memory only. Never serialize the credential.
        self.state_file = data_dir / "desktop-sharing.json"
        self.lock = threading.RLock()
        self.server = self.worker = None
        self.relay = Relay(self)

    def saved_base(self):
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return local_comfy(data["sharedComfyBase"])
        except (OSError, ValueError, KeyError, TypeError):
            return "http://127.0.0.1:8188"

    def set_device_comfy(self, value):
        base = local_comfy(value)
        with self.lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            # Old sharing switches, addresses and codes are never reactivated.
            updated = json_bytes({"sharedComfyBase": base})
            if not self.state_file.exists() or self.state_file.read_bytes() != updated:
                atomic_write(self.state_file, updated)
            if self.server:
                self.server.shared_comfy_base = base
        return {"ok": True}

    def ensure_local(self):
        with self.lock:
            if self.server:
                return self.server
            try:
                # Do not reuse the fixed port targeted by legacy reverse proxies.
                server = MobileServer(0, self.data_dir, "http://127.0.0.1:8188")
                server.device_defaults = lambda: self.device_defaults
                server.shared_comfy_base = self.saved_base()
                worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.15}, daemon=True)
                worker.start()
                self.server, self.worker = server, worker
                return server
            except (OSError, ValueError) as exc:
                raise SharingError("无法启动本机共享工作区，请检查项目目录。") from exc

    def restore(self):
        try:
            self.relay.start()
        except (SharingError, OSError, ValueError):
            self.relay.error = "国内共享恢复失败，请重新开启"

    def close(self):
        with self.lock:
            self.relay.close()
            if self.server:
                self.server.shutdown()
                self.server.server_close()
                self.worker.join(timeout=2)
                self.server = self.worker = None
