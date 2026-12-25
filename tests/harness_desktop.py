"""Test real dsh with its outbound fetch mocked, including a skill tool call."""
import http.client
import os
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(sys.argv[1]).resolve() if len(sys.argv)>1 else ROOT/"packaging/windows"))
sys.path.insert(1, str(ROOT))
import canvas_packaged_launcher as desk
import canvas_harness

with tempfile.TemporaryDirectory() as temp, desk.ThreadingHTTPServer(("127.0.0.1",0),desk.InstalledHandler) as server:
    base = f"http://127.0.0.1:{server.server_port}"
    mock = Path(shutil.copy(ROOT/"tests/harness_mock.mjs", temp))
    browser_node = shutil.which("node")
    if len(sys.argv)>1:
        # Only the browser driver uses the test machine's Node. The app has no system Node or npm.
        os.environ["LOCALAPPDATA"] = temp
        os.environ["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
        assert shutil.which("node") is None
        assert Path(canvas_harness.runtime()[0]) == Path(sys.argv[1]).resolve()/"harness/node.exe"
    node,*args=canvas_harness.runtime()
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        for headers in ({},{"Origin":"https://example.org","X-Canvas-Harness":"1"}):
            conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
            conn.request("POST","/_canvas/harness/status",headers=headers)
            assert conn.getresponse().status==403
            conn.close()
        with patch.object(canvas_harness,"runtime",return_value=[node,"--import",mock.as_uri(),*args]):
            subprocess.run([browser_node,str(ROOT/"tests/harness_ui.cjs"),base],check=True,timeout=60)
        reports=[json.loads(line) for line in (Path(temp)/"report.jsonl").read_text("utf-8").splitlines()]
        messages=[r for r in reports if r.get("messages")]
        assert len(messages)==2 and not messages[0]["skill"] and messages[1]["skill"]
        assert all(r["tools"]==["skill"] for r in messages)
        assert "16:9" in json.dumps(messages[0]["messages"])
        assert "sk-local-test" not in json.dumps(messages)
        print("PASS real ACP / only skill exposed / tool response / memory")
    finally:
        server.shutdown()
