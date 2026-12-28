"""Windows launcher for the bundled canvas, with local instance detection."""

import argparse
import contextlib
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import winreg
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

APP_DIR = Path(__file__).resolve().parent
DESKTOP = APP_DIR / "InfiniteCanvas.exe"
sys.path.insert(0, str(APP_DIR))
from server import API_BEARER, ApiNoRedirect, ApiProxyError, CanvasHandler
from mobile.desktop_sharing import DesktopSharing, SharingError

LOOPBACK = "127.0.0.1"
PORTS = (8123, 8124)
MARKER = "infinite-canvas-packaged-v1"
INSTALLATION = hashlib.sha256(os.path.normcase(str(APP_DIR)).encode("utf-8")).hexdigest()[:24]
STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "InfiniteCanvas"
STATE_PATH = STATE_DIR / ("launcher-" + INSTALLATION + ".json")
STATUS_PATH = "/_canvas/status"
STOP_PATH = "/_canvas/shutdown"
STOP_HEADER = "X-Canvas-Shutdown-Key"
UPDATE_PATH = "/_canvas/update"
UPDATE_INSTALL_PATH = "/_canvas/update/install"
UPDATE_PROGRESS_PATH = "/_canvas/update/progress"
SHARE_SETTINGS_PATH = "/_canvas/share"
SHARED_ROUTE = re.compile(
    r"/_shared/(?:status|workspace|client\.js|mobile\.css|(?:assets|uploads)/[A-Za-z0-9_-]{1,160}|jobs/[A-Za-z0-9_-]{1,128})"
)
SHARED_REQUEST_HEADERS = ("Content-Length", "Content-Type", "If-None-Match",
                          "X-Canvas-Client", "X-Canvas-Kind", "X-Canvas-Name", "X-Canvas-Upload")
SHARED_RESPONSE_HEADERS = ("Content-Length", "Content-Type", "Content-Disposition",
                           "Content-Security-Policy", "X-Canvas-Kind", "X-Canvas-Name", "X-Content-Type-Options")
INSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\InfiniteCanvas"
UPDATE_REPOSITORY = "d839742063-ui/infinite-canvas-releases"
RELEASE_API = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"
RELEASE_HTTP = build_opener(ApiNoRedirect())
RELEASE_TAG = re.compile(r"v?([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})")
RELEASE_JSON_LIMIT = 512 * 1024
RELEASE_INSTALLER_LIMIT = 128 * 1024 * 1024
RELEASE_DIGEST = re.compile(r"sha256:([a-fA-F0-9]{64})")
RELEASE_CACHE_PATH = STATE_DIR / ("release-cache-" + INSTALLATION + ".json")
RELEASE_CACHE_MAX_AGE = 7 * 24 * 3600  # 缓存最多信任 7 天，避免陈旧版本误报


class ReleaseDownloadRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (target.scheme != "https" or target.port not in (None, 443) or target.username is not None or
                target.hostname not in ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")):
            raise ValueError("GitHub redirected the installer to an unexpected destination.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


RELEASE_DOWNLOAD = build_opener(ReleaseDownloadRedirect())


def latest_release():
    release_request = Request(RELEASE_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "InfiniteCanvas-Windows",
    })
    try:
        with RELEASE_HTTP.open(release_request, timeout=8) as response:
            data = response.read(RELEASE_JSON_LIMIT + 1)
    except HTTPError as error:
        with error:
            if error.code == 404:
                return None
            raise
    if len(data) > RELEASE_JSON_LIMIT:
        raise ValueError("Release response is too large.")
    release = json.loads(data)
    if not isinstance(release, dict):
        raise ValueError("Invalid release response.")
    tag = release.get("tag_name")
    version = RELEASE_TAG.fullmatch(tag) if isinstance(tag, str) else None
    if not version or release.get("draft") is not False or release.get("prerelease") is not False:
        return None
    version = version.group(1)
    assets = release.get("assets")
    if not isinstance(assets, list):
        return None
    installer_suffix = f"-v{version}-Setup-Windows-x64.exe"
    matches = []
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("state") != "uploaded":
            continue
        name = asset.get("name")
        if (isinstance(name, str) and len(name) <= 180 and name.endswith(installer_suffix) and
                re.fullmatch(r"[\w.-]+", name) and type(asset.get("size")) is int and asset["size"] > 0):
            matches.append(asset)
    if not matches:
        return None
    preferred = "InfiniteCanvas" + installer_suffix
    installer = next((item for item in matches if item["name"] == preferred), matches[0])
    filename = installer["name"]
    digest = RELEASE_DIGEST.fullmatch(installer.get("digest") or "") if isinstance(installer.get("digest"), str) else None
    notes = release.get("body")
    result = {
        "version": version,
        "downloadUrl": f"https://github.com/{UPDATE_REPOSITORY}/releases/download/{tag}/{quote(filename, safe='')}",
        "notes": notes.strip()[:2000] if isinstance(notes, str) else "",
        "sha256": digest.group(1).lower() if digest and installer["size"] <= RELEASE_INSTALLER_LIMIT else "",
        "size": installer["size"],
    }
    remember_release(result)
    return result


def remember_release(release):
    """Persist a successfully fetched release so update checks survive GitHub outages."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        payload = {"ts": time.time(), "release": release}
        tmp = RELEASE_CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, RELEASE_CACHE_PATH)
    except (OSError, ValueError, TypeError):
        pass


def cached_release():
    """Return the last good release if it is recent enough, otherwise None."""
    try:
        payload = json.loads(RELEASE_CACHE_PATH.read_text(encoding="utf-8"))
        ts = payload.get("ts")
        release = payload.get("release")
        if (isinstance(ts, (int, float)) and isinstance(release, dict) and
                isinstance(release.get("version"), str) and
                0 <= time.time() - float(ts) <= RELEASE_CACHE_MAX_AGE):
            return release
    except (OSError, ValueError, TypeError):
        pass
    return None


def read_installed_version():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INSTALL_KEY) as key:
        location, _ = winreg.QueryValueEx(key, "InstallLocation")
        version, _ = winreg.QueryValueEx(key, "DisplayVersion")
    if Path(location).resolve() != APP_DIR or not RELEASE_TAG.fullmatch(version):
        raise ValueError("Could not verify the canvas installation.")
    return tuple(map(int, version.split(".")))


def download_update(release, destination, report):
    expected_size, expected_hash = release["size"], release["sha256"]
    digest, size = hashlib.sha256(), 0
    deadline = time.monotonic() + 300
    req = Request(release["downloadUrl"], headers={"User-Agent": "InfiniteCanvas-Windows"})
    report("downloading", 0, expected_size)
    with RELEASE_DOWNLOAD.open(req, timeout=20) as response, destination.open("xb") as file:
        for chunk in iter(lambda: response.read(128 * 1024), b""):
            if time.monotonic() > deadline:
                raise TimeoutError("Update download timed out.")
            size += len(chunk)
            if size > expected_size:
                raise ValueError("Installer size differs from the release.")
            digest.update(chunk)
            file.write(chunk)
            report("downloading", size, expected_size)
    report("verifying", size, expected_size)
    if size != expected_size or not hmac.compare_digest(digest.hexdigest(), expected_hash):
        raise ValueError("Installer checksum differs from the release.")


def start_update_worker(release, report):
    stage = Path(tempfile.mkdtemp(prefix="infinite-canvas-update-"))
    installer, worker = stage / "update.exe", stage / "CanvasUpdate.exe"
    try:
        download_update(release, installer, report)
        shutil.copyfile(APP_DIR / worker.name, worker)
        return subprocess.Popen([str(worker), str(APP_DIR), release["version"], release["sha256"]], cwd=stage)
    except Exception:
        installer.unlink(missing_ok=True)
        worker.unlink(missing_ok=True)
        stage.rmdir()
        raise


class InstalledHandler(CanvasHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        port = self.server.server_address[1]
        hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        path = self.path.split("?", 1)[0]
        proxy = path.startswith(("/comfy/", "/ark/", "/deepseek/", "/_canvas/harness/", "/tela/", "/tela-control/")) or SHARED_ROUTE.fullmatch(path)
        private = proxy or path in (STATUS_PATH, STOP_PATH, UPDATE_PATH, UPDATE_INSTALL_PATH, UPDATE_PROGRESS_PATH,
                                    SHARE_SETTINGS_PATH, "/_canvas/pool", "/_canvas/device-defaults", "/_canvas/video-compatible")
        if host not in hosts or (origin and origin not in {"http://" + item for item in hosts}):
            self.local_reply(403)
            return False
        if private and self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin"):
            self.local_reply(403)
            return False
        if not private and path not in ("/", "/index.html", "/favicon.ico", "/canvas.ico", "/roughcut.mjs", "/vendor/mediabunny.min.mjs"):
            self.local_reply(404)
            return False
        return True

    def log_message(self, format, *args):
        if sys.stderr is not None:
            super().log_message(format, *args)

    def local_reply(self, status, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        BaseHTTPRequestHandler.end_headers(self)
        if data:
            self.wfile.write(data)

    def do_GET(self):
        target = urlsplit(self.path)
        if target.path == SHARE_SETTINGS_PATH:
            self.local_reply(200, self.server.sharing.relay.status())
            return
        if SHARED_ROUTE.fullmatch(target.path):
            self.forward_shared("GET", target.path)
            return
        if target.path in ("/", "/index.html") and parse_qs(target.query).get("shared") == ["1"]:
            page = (APP_DIR / "index.html").read_text(encoding="utf-8")
            entries = '<link rel="stylesheet" href="/_shared/mobile.css">\n<script src="/_shared/client.js"></script>'
            body = page.replace("</head>", entries + "\n</head>", 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == UPDATE_PROGRESS_PATH:
            progress = self.server.update_progress
            worker = self.server.update_worker
            if progress and progress["phase"] == "installing" and worker is not None:
                code = worker.poll()
                if code is not None:
                    progress = {**progress, "phase": "failed" if code else "done"}
            self.local_reply(200, {"progress": progress})
            return
        if self.path == UPDATE_PATH:
            try:
                release = latest_release()
            except (OSError, ValueError, RecursionError, http.client.HTTPException):
                release = cached_release()
                if release is None:
                    self.local_reply(502, {"error": "暂时无法连接 GitHub 检查更新。"})
                    return
                # 网络异常但本地有最近的成功缓存，仍返回 200 让前端可以提示
            self.local_reply(200, {"latest": release})
            return
        if self.path != STATUS_PATH:
            if self.path == "/favicon.ico":
                self.path = "/canvas.ico"
            super().do_GET()
            return
        self.local_reply(200, {"application": MARKER, "installation": INSTALLATION})

    def do_POST(self):
        if self.path == "/_canvas/device-defaults":
            if (not self.api_same_origin() or self.headers.get("Sec-Fetch-Site") != "same-origin"
                    or self.headers.get("Origin") != "http://" + self.headers.get("Host", "")):
                return self.local_reply(403, {"error": "仅限桌面端"})
            try:
                data = json.loads(self.api_read_body("设备参数", 512 * 1024))
                params, key = data["initial"], data["key"]
                if (not isinstance(params, dict) or set(params) != {"image", "video", "params"}
                        or not isinstance(params["params"], dict) or not isinstance(key, str)
                        or len(key) > 2041 or (key and not API_BEARER.fullmatch("Bearer " + key))):
                    raise ValueError()
                self.server.sharing.device_defaults = (params, key)
            except (ApiProxyError, KeyError, ValueError, TypeError):
                return self.local_reply(400, {"error": "设备参数格式错误"})
            return self.local_reply(200, {"ok": True})
        if self.path == "/_canvas/pool":
            pool = self.server.sharing.relay.pool
            if self.headers.get("Origin") or not hmac.compare_digest(pool.key.encode(), self.headers.get("X-Canvas-Pool", "").encode()):
                self.local_reply(403, {"error":"请通过本机 MCP 调用"})
                return
            try:
                data = json.loads(self.api_read_body("算力池", 32768))
                self.local_reply(200, pool.tool(data["name"], data["args"]))
            except ValueError as exc:
                self.local_reply(400, {"error":str(exc)})
            except (ApiProxyError, KeyError, TypeError, OSError):
                self.local_reply(400, {"error":"请检查算力池参数与文件权限"})
            return
        if self.path == SHARE_SETTINGS_PATH:
            self.change_sharing()
            return
        if self.path == UPDATE_INSTALL_PATH:
            self.install_update()
            return
        if self.path != STOP_PATH:
            super().do_POST()
            return
        supplied = self.headers.get(STOP_HEADER, "").encode("utf-8")
        expected = self.server.shutdown_key.encode("ascii")
        if not hmac.compare_digest(supplied, expected):
            self.local_reply(403)
            return
        self.local_reply(204)
        self.wfile.flush()
        self.server.shutdown()

    def change_sharing(self):
        if (self.headers.get("Sec-Fetch-Site") != "same-origin" or
                self.headers.get("Origin") != "http://" + self.headers.get("Host", "")):
            self.local_reply(403, {"error": "请从桌面端的共享设置操作。"})
            return
        try:
            data = json.loads(self.api_read_body("画布共享", 4096))
            if isinstance(data, dict) and "action" in data:
                action = data.get("action")
                if action == "pool-result":
                    pool=self.server.sharing.relay.pool
                    job=pool.records.get(str(data.get("job")))
                    if not job or job["state"]!="completed":
                        return self.local_reply(404)
                    path=Path(job["result"])
                    if not path.is_file() or path.resolve().parent!=pool.results.resolve() or path.stem!=job["id"]:
                        return self.local_reply(404)
                    with path.open("rb") as f:
                        self.send_response(200)
                        self.send_header("Content-Length",str(path.stat().st_size))
                        self.send_header("Content-Type",self.guess_type(str(path)))
                        self.send_header("Cache-Control","no-store")
                        self.end_headers()
                        shutil.copyfileobj(f,self.wfile)
                    return
                if action in ("pool-status","pool-save","pool-check"):
                    pool=self.server.sharing.relay.pool
                    try:
                        self.local_reply(200,pool.devices() if action=="pool-check" else pool.settings(data))
                    except ValueError as exc:
                        self.local_reply(400,{"error":str(exc)})
                    return
                if isinstance(action, str) and action.startswith("relay-"):
                    try:
                        self.local_reply(200, self.server.sharing.relay.change(data))
                    except (OSError, http.client.HTTPException):
                        self.local_reply(503, {"error":"无法连接国内共享入口，请检查网络和服务器状态"})
                    except ValueError as exc:
                        self.local_reply(400, {"error":str(exc)})
                    return
                if action == "set-device-comfy":
                    self.local_reply(200, self.server.sharing.set_device_comfy(data.get("baseUrl")))
                    return
            self.local_reply(400, {"error": "仅支持国内共享，请更新画布后重试。"})
        except ApiProxyError as error:
            self.local_reply(error.status, {"error": str(error)})
        except SharingError as error:
            self.local_reply(409, {"error": str(error)})
        except ValueError as error:
            self.local_reply(400, {"error": str(error)})
        except OSError:
            self.local_reply(500, {"error": "无法更新共享状态，请检查共享目录。"})

    def do_PUT(self):
        target = urlsplit(self.path)
        if not SHARED_ROUTE.fullmatch(target.path) or target.path in ("/_shared/status", "/_shared/client.js", "/_shared/mobile.css"):
            self.local_reply(404)
            return
        if self.headers.get("X-Canvas-Client") != "1":
            self.local_reply(403)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"\d{1,10}", lengths[0]):
            self.local_reply(400)
            return
        if int(lengths[0]) > 512 * 1024 * 1024:
            self.local_reply(413)
            return
        self.forward_shared("PUT", target.path)

    def forward_shared(self, method, path):
        try:
            workspace = self.server.sharing.ensure_local()
        except SharingError as exc:
            self.local_reply(503, {"error": str(exc)})
            return
        connection = http.client.HTTPConnection(LOOPBACK, workspace.server_port, timeout=20)
        sent = False
        try:
            connection.putrequest(method, path)
            for name in SHARED_REQUEST_HEADERS:
                value = self.headers.get(name)
                if value is not None:
                    connection.putheader(name, value)
            connection.endheaders()
            remaining = int(self.headers.get("Content-Length", "0")) if method == "PUT" else 0
            while remaining:
                chunk = self.rfile.read(min(remaining, 128 * 1024))
                if not chunk:
                    raise OSError("Request closed during upload.")
                connection.send(chunk)
                remaining -= len(chunk)
            with connection.getresponse() as response:
                self.send_response(response.status)
                for name in SHARED_RESPONSE_HEADERS:
                    value = response.getheader(name)
                    if value is not None:
                        self.send_header(name, value)
                self.send_header("Cache-Control", "no-store")
                BaseHTTPRequestHandler.end_headers(self)
                sent = True
                shutil.copyfileobj(response, self.wfile, length=128 * 1024)
        except (OSError, http.client.HTTPException, ValueError):
            if not sent:
                self.local_reply(503, {"error": "共享画布服务未连接。"})
        finally:
            connection.close()

    def install_update(self):
        if (self.headers.get("Sec-Fetch-Site") != "same-origin" or
                self.headers.get("Origin") != "http://" + self.headers.get("Host", "")):
            self.local_reply(403, {"error": "请在画布中点「立即更新」。"})
            return
        try:
            request_body = json.loads(self.api_read_body("画布更新", 1024))
            version = request_body.get("version") if isinstance(request_body, dict) else None
            tag = RELEASE_TAG.fullmatch(version) if isinstance(version, str) else None
            if not tag or tag.group(1) != version:
                raise ValueError("Invalid release version.")
            attempt = request_body.get("attempt", "")
            if not isinstance(attempt, str) or not re.fullmatch(r"[a-zA-Z0-9-]{0,64}", attempt):
                raise ValueError("Invalid update attempt.")
        except ApiProxyError as error:
            self.local_reply(error.status, {"error": str(error)})
            return
        except (ValueError, RecursionError):
            self.local_reply(400, {"error": "更新版本无效，请重新检查。"})
            return

        if not self.server.update_lock.acquire(blocking=False):
            self.local_reply(409, {"error": "已有更新正在进行。"})
            return
        def report(phase, received=0, total=0):
            self.server.update_progress = {
                "attempt": attempt, "phase": phase, "received": received, "total": total,
            }
        try:
            worker = self.server.update_worker
            if worker is not None and worker.poll() is None:
                self.local_reply(409, {"error": "已有更新正在进行。"})
                return
            report("checking")
            release = latest_release()
            if not release or release["version"] != version or tuple(map(int, version.split("."))) <= read_installed_version():
                self.local_reply(409, {"error": "可用版本已变化，请重新打开画布检查更新。"})
                return
            if not release["sha256"]:
                self.local_reply(409, {"error": "这个版本没有可用的安装包校验信息，请手动下载。"})
                return
            self.server.update_worker = start_update_worker(release, report)
            report("installing")
            self.local_reply(202, {"started": True})
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            self.local_reply(502, {"error": "安装包下载或校验失败。请重试，或使用「手动下载」。"})
        finally:
            self.server.update_lock.release()


class InstalledServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, *args):
        self.update_lock = threading.Lock()
        self.update_worker = None
        self.update_progress = None
        self.sharing = DesktopSharing(STATE_DIR.parent / "InfiniteCanvasMobilePreview")
        super().__init__(*args)

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def request(port, method, path, headers=None):
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=0.7)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read(4096)
    finally:
        connection.close()


def is_ours(port):
    try:
        status, payload = request(port, "GET", STATUS_PATH)
        return status == 200 and json.loads(payload) == {
            "application": MARKER,
            "installation": INSTALLATION,
        }
    except (OSError, ValueError, http.client.HTTPException):
        return False


def read_state():
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {}


def write_state(port, key):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    pending = STATE_PATH.with_suffix(".tmp")
    pending.write_text(json.dumps({"port": port, "key": key}), encoding="utf-8")
    pending.replace(STATE_PATH)


@contextlib.contextmanager
def startup_lock():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    release = kernel.ReleaseMutex
    release.argtypes = (wintypes.HANDLE,)
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    handle = create(None, False, "Local\\InfiniteCanvas-" + INSTALLATION)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if wait(handle, 8000) not in (0, 128):
            raise RuntimeError("画布正在启动或关闭，请稍后再试。")
        try:
            yield
        finally:
            release(handle)
    finally:
        close(handle)


def start_server(port, key):
    server = InstalledServer((LOOPBACK, port), InstalledHandler)
    server.shutdown_key = key
    if port:
        server.sharing.relay.pool.start(server.server_port)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    worker.start()
    if port and server.sharing.relay.state.get("enabled"):
        threading.Thread(target=server.sharing.restore, daemon=True).start()
    return server, worker


def wait_until_ready(port):
    for _ in range(20):
        try:
            if is_ours(port) and request(port, "HEAD", "/index.html")[0] == 200:
                return
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(0.05)
    raise RuntimeError("画布服务已启动，但无法读取首页。请重新安装。")


def stop_server(server, worker):
    server.shutdown()
    worker.join(timeout=2)
    server.server_close()
    server.sharing.relay.pool.stop.set()
    server.sharing.close()


def stop_existing(state, requested_port):
    port = requested_port if requested_port is not None else state.get("port")
    if type(port) is not int or not 1024 <= port <= 65535 or not is_ours(port):
        return
    key = state.get("key")
    if not isinstance(key, str) or not key:
        raise RuntimeError("无法核对正在运行的画布。请关闭它后重试。")
    status, _ = request(port, "POST", STOP_PATH, {STOP_HEADER: key})
    if status != 204:
        raise RuntimeError("无法关闭正在运行的画布。请关闭它后重试。")
    for _ in range(35):
        if not is_ours(port):
            return
        time.sleep(0.05)
    raise RuntimeError("画布仍在关闭，请稍后重试。")


def ordered_ports(state, requested_port=None):
    if requested_port is not None:
        return (requested_port,)
    preferred = state.get("port")
    if type(preferred) is not int or not 1024 <= preferred <= 65535:
        return PORTS
    return (preferred,) + tuple(port for port in PORTS if port != preferred)


def notify(text, quiet=False, error=True):
    if sys.stderr is not None:
        print(text, file=sys.stderr)
    if not quiet:
        ctypes.windll.user32.MessageBoxW(None, text, "无限画布", 0x10 if error else 0x40)


def close_desktop_window():
    if DESKTOP.is_file():
        result = subprocess.run([str(DESKTOP), "--close"], cwd=APP_DIR, timeout=8, check=False)
        if result.returncode:
            raise RuntimeError("请关闭无限画布窗口后重试。")


def open_desktop_window(port):
    launch = [str(DESKTOP), "--url", "http://localhost:%d/index.html" % port]
    for flag, variable in (("--profile", "INFINITE_CANVAS_WEBVIEW_PROFILE"),
                           ("--smoke-marker", "INFINITE_CANVAS_SMOKE_MARKER")):
        value = os.environ.get(variable)
        if value:
            launch.extend((flag, value))
    subprocess.Popen(launch, cwd=APP_DIR)


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--shutdown", action="store_true")
    modes.add_argument("--self-test", action="store_true")
    modes.add_argument("--no-browser", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--server-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=os.environ.get("INFINITE_CANVAS_PORT"), help="local port for the installed canvas")
    args = parser.parse_args()
    if args.server_only and not args.shutdown:
        parser.error("--server-only requires --shutdown")
    if args.port is not None and not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")

    service = None
    worker = None
    try:
        if args.shutdown:
            with startup_lock():
                if not args.server_only:
                    close_desktop_window()
                stop_existing(read_state(), args.port)
            return 0

        if not (APP_DIR / "index.html").is_file():
            raise RuntimeError("找不到画布首页，请重新安装。")
        if not (args.no_browser or args.self_test) and not DESKTOP.is_file():
            raise RuntimeError("找不到独立画布窗口程序，请重新安装。")

        key = secrets.token_urlsafe(32)
        if args.self_test:
            service, worker = start_server(0, key)
            port = service.server_address[1]
            wait_until_ready(port)
            for path in ("/ark/image/models", "/ark/video/check"):
                status, payload = request(port, "GET", path)
                if status != 401 or not json.loads(payload).get("error"):
                    raise RuntimeError("画布服务未提供方舟接口。")
            status, payload = request(port, "POST", "/deepseek/chat")
            if status != 401 or not json.loads(payload).get("error"):
                raise RuntimeError("画布服务未提供 DeepSeek 对话接口。")
            status, payload = request(port, "POST", "/_canvas/harness/status")
            if status != 403 or not json.loads(payload).get("error"):
                raise RuntimeError("Harness 接口应拒绝非画布来源。")
            status, _ = request(port, "GET", UPDATE_PATH, {"Sec-Fetch-Site": "cross-site"})
            if status != 403:
                raise RuntimeError("画布更新接口必须限制为本机访问。")
            if sys.stdout is not None:
                print("Canvas self-test passed.")
            return 0

        with startup_lock():
            state = read_state()
            ports = ordered_ports(state, args.port)
            port = next((candidate for candidate in ports if is_ours(candidate)), None)
            if port is None:
                for candidate in ports:
                    try:
                        service, worker = start_server(candidate, key)
                    except OSError:
                        continue
                    port = candidate
                    wait_until_ready(port)
                    write_state(port, key)
                    break
            if port is None:
                choices = "、".join(map(str, ports))
                raise RuntimeError("本机端口 " + choices + " 正被其他程序使用。关闭占用程序后可重新启动画布。")

        if not args.no_browser:
            previous = state.get("port")
            if isinstance(previous, int) and previous != port:
                notify("之前使用的端口 %d 已被占用。本次在端口 %d 打开画布，旧端口的项目仍保留在本机。" %
                       (previous, port), args.quiet, error=False)
            open_desktop_window(port)

        if worker is not None:
            while worker.is_alive():
                worker.join(timeout=1)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        notify("无限画布启动或关闭失败。\n\n" + str(error), args.quiet or args.self_test)
        return 1
    finally:
        if service is not None:
            stop_server(service, worker)


if __name__ == "__main__":
    raise SystemExit(main())
