"""No real devices or customer state. Exercise migration and the removed ingress paths."""
import http.client
import json
import tempfile
from pathlib import Path
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import local_comfy
from mobile.desktop_sharing import DesktopSharing
from mobile.pool import address, routes
from mobile.pool_comfy import Comfy


class RelayOnly(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_no_remote_direct(self):
        for host in ("100.100.137.7", "studio.example.ts.net", "192.168.0.2", "example.org",
                     "127.0.0.1@host", "[fd7a:115c:a1e0::1]", "localhost.example.net"):
            for check in (local_comfy, address, Comfy):
                with self.subTest(host=host, check=check), self.assertRaises(ValueError):
                    check("http://" + host + ":8188")
        self.assertEqual(local_comfy("http://localhost:8189/"), "http://127.0.0.1:8189")
        self.assertEqual(local_comfy("http://[::1]:8188"), "http://[::1]:8188")
        self.assertEqual(address("a"*24), "a"*24)

    def test_legacy_settings(self):
        legacy = dict(enabled=True, publicEnabled=True, sharedComfyBase="http://100.100.137.7:18188")
        (self.root/"desktop-sharing.json").write_text(json.dumps(legacy))
        (self.root/"Pool").mkdir()
        r = "local http://127.0.0.1:8188 moss\nold http://100.100.137.7:18188 h3\nremote "+"a"*24+" h3"
        (self.root/"Pool"/"state.json").write_text(json.dumps(dict(config=dict(enabled=True,routes=r),jobs={})))
        sharing = DesktopSharing(self.root)
        self.addCleanup(sharing.close)
        with patch("socket.create_connection", side_effect=AssertionError("Unexpected network call")):
            sharing.restore()
            self.assertIsNone(sharing.server)
            self.assertEqual(sharing.saved_base(), "http://127.0.0.1:8188")
            self.assertFalse(sharing.relay.pool.cfg["enabled"])
            self.assertEqual(set(routes(sharing.relay.pool.cfg["routes"])), {"local","remote"})
            with self.assertRaises(ValueError):
                sharing.set_device_comfy(legacy["sharedComfyBase"])
            sharing.set_device_comfy("http://127.0.0.1:8189")
            self.assertEqual(sharing.saved_base(),"http://127.0.0.1:8189")

    def test_local_workspace_only(self):
        sharing = DesktopSharing(self.root)
        self.addCleanup(sharing.close)
        local = sharing.ensure_local()
        def get(path, **headers):
            c = http.client.HTTPConnection(*local.server_address,timeout=3)
            try:
                c.request("GET",path,headers=headers)
                with c.getresponse() as res:
                    res.read()
                    return res.status
            finally:
                c.close()
        self.assertEqual(get("/_shared/status"),200)
        self.assertEqual(get("/_shared/status", **{"Tailscale-User-Login":"example"}),403)
        self.assertEqual(get("/_shared/status", **{"X-Forwarded-Host":"old.example"}),403)
        self.assertEqual(get("/_canvas_funnel/"),404)
        self.assertEqual(get("/comfy/system_stats", **{"X-Comfy-Base":"http://10.0.0.1:8188"}),400)
        self.assertEqual(get("/comfy/ws?__base=http://100.64.0.1:8188",Upgrade="websocket"),400)
