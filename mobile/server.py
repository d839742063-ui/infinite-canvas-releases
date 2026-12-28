"""Mobile entry for the shared Infinite Canvas workspace."""

import argparse
from collections import OrderedDict
import hashlib
import http.client
import json
import mimetypes
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MOBILE = Path(__file__).resolve().parent
ROOT = MOBILE.parent
sys.path.insert(0, str(ROOT))
from server import ApiProxyError, ApiNoRedirect, CanvasHandler, local_comfy

WORKSPACE_LIMIT = 32 * 1024 * 1024
MEDIA_LIMIT = 512 * 1024 * 1024
UPLOAD_CHUNK = 1024 * 1024
UPLOAD_ROUTE = re.compile(r"/_shared/uploads/([A-Za-z0-9_-]{1,160})")
UPLOAD_HEADER = re.compile(r"([a-f0-9]{64}):([1-9][0-9]{0,9}):(?:probe|([0-9]{1,10}):([a-f0-9]{64}))")
ASSET_ROUTE = re.compile(r"/_shared/assets/([A-Za-z0-9_-]{1,160})")
THUMBNAIL_TOOL = MOBILE / "CanvasThumbnail.exe"
PREVIEW_CACHE_BYTES = 12 * 1024 * 1024
JOB_ROUTE = re.compile(r"/_shared/jobs/([A-Za-z0-9_-]{1,128})")
COMFY_READ = re.compile(r"/comfy/(?:system_stats|queue|view|ws|history/[A-Za-z0-9_-]{1,128}|object_info/[^/]+)")
COMFY_WRITE = {"/comfy/prompt", "/comfy/upload/image", "/comfy/interrupt", "/comfy/queue"}
COMFY_TRANSFER = {"/comfy/transfer/start", "/comfy/transfer/status", "/comfy/transfer/cancel"}
MEDIA_TYPE = re.compile(r"(?:image|video|audio)/[A-Za-z0-9.+-]{1,60}")
def json_bytes(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def asset_hashes(path):
    # WebCrypto only hashes one buffer at a time. Compare a digest of the
    # ordered chunk hashes, while also saving the ordinary SHA-256 for Comfy.
    manifest, content = hashlib.sha256(), hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(UPLOAD_CHUNK):
            manifest.update(hashlib.sha256(chunk).digest())
            content.update(chunk)
    return manifest.hexdigest(), content.hexdigest()


def image_preview(path):
    """Decode outside the server process. A missing codec must never hide the source."""
    if not THUMBNAIL_TOOL.is_file():
        return None
    try:
        result = subprocess.run(
            [str(THUMBNAIL_TOOL), str(path.resolve())], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    data = result.stdout
    if result.returncode:
        return None
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg", data
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", data
    return None


class Workspace:
    def __init__(self, data_root):
        self.lock = threading.Lock()
        self.jobs = {}
        self.assets = data_root / "assets"
        self.assets.mkdir(parents=True, exist_ok=True)
        self.incoming = data_root / "incoming"
        self.incoming.mkdir(parents=True, exist_ok=True)
        self.upload_lock = threading.Lock()
        self.preview_cache = OrderedDict()
        self.preview_bytes = 0
        self.preview_lock = threading.Lock()
        # Duplicate requests for one image share a worker. Never hold the
        # workspace lock while decoding an image or writing to the network.
        self.preview_workers = [threading.Lock(), threading.Lock()]
        self.sources = {}
        self.next_cleanup = 0
        self.clean_uploads()
        self.path = data_root / "workspace.json"
        self.current = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {
            "revision": 0, "workspace": None
        }

    def preview(self, path, stat):
        if stat.st_size <= 32 * 1024:
            return None
        key = (path.name, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        with self.preview_workers[hash(key) % len(self.preview_workers)]:
            with self.preview_lock:
                if key in self.preview_cache:
                    self.preview_cache.move_to_end(key)
                    return self.preview_cache[key]
            result = image_preview(path)
            if result and len(result[1]) >= stat.st_size:
                result = None
            with self.preview_lock:
                self.preview_cache[key] = result
                if result:
                    self.preview_bytes += len(result[1])
                while self.preview_bytes > PREVIEW_CACHE_BYTES or len(self.preview_cache) > 512:
                    _, old = self.preview_cache.popitem(last=False)
                    if old:
                        self.preview_bytes -= len(old[1])
            return result

    def commit(self, revision, workspace):
        with self.lock:
            if revision != self.current["revision"]:
                return None
            changed = {"revision": revision + 1, "workspace": workspace}
            atomic_write(self.path, json_bytes(changed))
            self.current = changed
            return changed["revision"]

    def clean_uploads(self):
        if self.next_cleanup > time.monotonic():
            return
        self.next_cleanup = time.monotonic() + 3600
        for path in self.incoming.glob("*.part"):
            try:
                if re.fullmatch(r"[a-f0-9]{64}\.part", path.name) and path.stat().st_mtime < time.time() - 86400:
                    path.unlink()
            except OSError:
                pass

    def publish_asset(self, key, pending, meta):
        with self.lock:
            pending.replace(self.assets / (key + ".bin"))
            atomic_write(self.assets / (key + ".json"), json_bytes(meta))
        if "manifest" in meta:
            self.sources[meta["manifest"]] = key

    def reuse_asset(self, key, meta, total, manifest, pending):
        # Asset IDs are immutable in the shared editor. Re-check the digest
        # when importing an old project or reusing a file under another ID.
        source = key if (self.assets / (key + ".bin")).exists() else self.sources.get(manifest, key)
        file = self.assets / (source + ".bin")
        try:
            if file.stat().st_size != total:
                return False
            info = self.assets / (source + ".json")
            stored = json.loads(info.read_text(encoding="utf-8"))
            if not stored.get("manifest"):
                stored["manifest"], stored["sha256"] = asset_hashes(file)
                atomic_write(info, json_bytes(stored))
            if stored["manifest"] != manifest:
                return False
            if source != key:
                # A .part can be appended to after a crash, so never use
                # a hard link to the original when staging the new ID.
                shutil.copyfile(file, pending)
                self.publish_asset(key, pending, {**meta, "manifest": manifest, "sha256": stored["sha256"]})
            else:
                self.sources[manifest] = key
                pending.unlink(missing_ok=True)
            return True
        except FileNotFoundError:
            return False

    def accept_chunk(self, key, meta, total, manifest, offset, chunk):
        # Only the local append/check is serialized, never the network read.
        with self.upload_lock:
            self.clean_uploads()
            token = hashlib.sha256(f"{key}:{total}:{manifest}".encode()).hexdigest()
            pending = self.incoming / (token + ".part")
            if ((offset is None or not pending.exists()) and
                    self.reuse_asset(key, meta, total, manifest, pending)):
                return total
            received = pending.stat().st_size if pending.exists() else 0
            if received > total:
                pending.unlink()
                received = 0
            if received != total and received % UPLOAD_CHUNK:
                # A process exit or a full disk can leave a partial chunk.
                received -= received % UPLOAD_CHUNK
                with pending.open("r+b") as stream:
                    stream.truncate(received)
            if offset == received:
                with pending.open("ab") as stream:
                    stream.write(chunk)
                received += len(chunk)
            if received == total:
                digest, sha256 = asset_hashes(pending)
                if digest != manifest:
                    pending.unlink(missing_ok=True)
                    return None
                self.publish_asset(key, pending, {**meta, "manifest": manifest, "sha256": sha256})
            return received


class MobileServer(ThreadingHTTPServer):
    def __init__(self, port, data_root, comfy_base):
        self.workspace = Workspace(data_root)
        self.comfy_base = local_comfy(comfy_base)
        self.device_defaults = lambda: (None, "")
        self.shared_comfy_base = self.comfy_base
        super().__init__(("127.0.0.1", port), MobileHandler)


class MobileHandler(CanvasHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, status, body=b"", mime="application/json; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            for item in value if isinstance(value, tuple) else (value,):
                self.send_header(name, item)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        BaseHTTPRequestHandler.end_headers(self)

    def parse_request(self):
        self.managed_comfy = False
        if not super().parse_request():
            return False
        scope = getattr(self, "relay_prefix", "")
        if scope:
            # This handler class is only constructed by the authenticated TLS worker.
            # Force one request, no loopback fallback for another device.
            self.close_connection = True
            if (not self.path.startswith(scope + "/") or
                    self.headers.get_all("Host", []) != [self.relay_host] or
                    self.headers.get_all("Origin", []) not in ([], ["https://" + self.relay_host]) or
                    self.headers.get("Cookie") or self.headers.get("Transfer-Encoding")):
                self.reply(403)
                return False
            self.path = self.path[len(scope):]
            if (self.path.startswith(("//","/_canvas","/_account")) or
                    urllib.parse.urlsplit(self.path).path in ("/_shared/sign-in", "/_shared/central-login")):
                self.reply(403)
                return False
            self.managed_comfy = True
        target = urllib.parse.urlsplit(self.path)
        self.route = target.path
        port = self.server.server_port
        local_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host_values = self.headers.get_all("Host", [])
        host = host_values[0].lower() if len(host_values) == 1 else ""
        if not scope and (
                self.client_address[0] != "127.0.0.1" or host not in local_hosts or
                self.headers.get_all("Origin", []) not in ([], ["http://" + host]) or
                self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none") or
                any(name.lower().startswith(("x-forwarded-", "tailscale-")) or name.lower() == "forwarded"
                    for name in self.headers)):
            self.close_connection = True
            self.reply(403)
            return False
        if self.command in ("POST", "PUT"):
            lengths = self.headers.get_all("Content-Length", [])
            maximum = MEDIA_LIMIT
            if self.route == "/_shared/workspace":
                maximum = WORKSPACE_LIMIT
            elif UPLOAD_ROUTE.fullmatch(self.route):
                maximum = UPLOAD_CHUNK
            elif self.route in COMFY_TRANSFER and self.route != "/comfy/transfer/start":
                maximum = 16 * 1024
            asset_write = bool(ASSET_ROUTE.fullmatch(self.route))
            if (self.route.startswith("/_shared/")
                    and self.headers.get("X-Canvas-Client") != "1"):
                self.close_connection = True
                self.reply(403)
                return False
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"\d{1,10}", lengths[0]):
                self.close_connection = True
                self.reply(400)
                return False
            self.body_size = int(lengths[0])
            if self.body_size > maximum:
                self.close_connection = True
                self.reply(413, json_bytes({"error": "文件超过试用版上传上限。"}))
                return False
            if asset_write and self.body_size == 0:
                self.reply(400)
                return False
        return True

    def device_preferences(self):
        if not getattr(self, "relay_prefix", ""):
            return {}
        initial, key = self.server.device_defaults()
        return {"deviceInitial": initial, "deviceDeepSeek": bool(key)}

    def api_authorization(self, provider):
        if (provider == "DeepSeek" and self.path == "/deepseek/chat" and getattr(self, "relay_prefix", "")
                and self.headers.get_all("Origin", []) == ["https://" + self.relay_host]
                and self.headers.get_all("X-Canvas-Device-Key", []) == ["1"]
                and not self.headers.get_all("Authorization")):
            key = self.server.device_defaults()[1]
            if not key:
                raise ApiProxyError(401, "电脑端的 DeepSeek Key 已清除，请重新设置。")
            return "Bearer " + key
        return super().api_authorization(provider)

    def api_same_origin(self):
        # parse_request already checked the loopback or authenticated hub origin.
        return True

    def page(self):
        raw = (ROOT / "index.html").read_text(encoding="utf-8")
        resources = (
            '<link rel="manifest" href="/_shared/manifest.webmanifest">\n'
            '<link rel="apple-touch-icon" href="/_shared/icon-192.png">\n'
            '<meta name="theme-color" content="#151515">\n'
            '<link rel="stylesheet" href="/_shared/mobile.css">\n'
            '<script src="/_shared/client.js"></script>'
        )
        scope = getattr(self, "relay_prefix", "")
        if scope:
            preferences = json_bytes(self.device_preferences()).decode("utf-8").replace("<", "\\u003c")
            resources += '<script type="application/json" id="deviceDefaults">' + preferences + '</script>'
            resources = resources.replace('="/_shared/', '="' + scope + '/_shared/')
            # The static manifest has an unscoped start URL.
            resources = resources.split("\n", 1)[1]
        raw = raw.replace("</head>", resources + "\n</head>", 1)
        raw = re.sub(r'(<p id="coverVersion" class="cover-version">)版本\s+', r'\g<1>移动预览版 ', raw, count=1)
        raw = raw.replace("按项目独立保存，所有内容都留在你的电脑上。", "项目和素材保存在这台电脑，手机、平板和电脑同步编辑。", 1)
        self.reply(200, raw.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        path = self.route
        if path in ("/", "/index.html"):
            self.page()
        elif path in ("/roughcut.mjs", "/vendor/mediabunny.min.mjs"):
            self.reply(200, (ROOT / path[1:]).read_bytes(), "text/javascript; charset=utf-8")
        elif path == "/_shared/workspace":
            workspace = self.server.workspace.current
            if self.headers.get("If-None-Match") == f'"{workspace["revision"]}"':
                self.reply(304)
            else:
                self.reply(200, json_bytes(workspace))
        elif path == "/_shared/status":
            self.reply(200, json_bytes({"application": "infinite-canvas-mobile-v1",
                                        "comfyBase": self.server.shared_comfy_base if self.managed_comfy else self.server.comfy_base,
                                        "comfyManaged": self.managed_comfy, **self.device_preferences()}))
        elif asset := ASSET_ROUTE.fullmatch(path):
            self.get_asset(asset[1])
        elif COMFY_READ.fullmatch(path):
            if path == "/comfy/ws":
                if self.headers.get("Upgrade", "").lower() != "websocket":
                    self.reply(400)
                    return
                if self.bind_comfy():
                    self.ws_proxy()
            else:
                if self.bind_comfy():
                    self.proxy("GET")
        elif path.startswith("/ark/"):
            self.ark_proxy("GET")
        else:
            name = path.removeprefix("/_shared/")
            if path.startswith("/_shared/") and name in (
                "client.js", "mobile.css", "manifest.webmanifest", "icon-192.png", "icon-512.png"
            ):
                resource = MOBILE / name
            elif path in ("/favicon.ico", "/canvas.ico", "/packaging/windows/canvas.ico"):
                installed_icon = ROOT / "canvas.ico"
                resource = installed_icon if installed_icon.is_file() else ROOT / "packaging" / "windows" / "canvas.ico"
            else:
                self.reply(404)
                return
            mime = "application/manifest+json" if resource.suffix == ".webmanifest" else mimetypes.guess_type(resource.name)[0]
            self.reply(200, resource.read_bytes(), mime or "application/octet-stream")

    def do_HEAD(self):
        if self.route in ("/", "/index.html") or ASSET_ROUTE.fullmatch(self.route):
            self.do_GET()
        else:
            self.reply(404)

    def do_POST(self):
        if self.route in COMFY_TRANSFER:
            if self.route != "/comfy/transfer/start" or self.bind_comfy():
                self.comfy_transfer()
        elif self.route in COMFY_WRITE:
            if self.bind_comfy():
                self.proxy("POST")
        elif self.route.startswith(("/deepseek/", "/ark/")):
            super().do_POST()
        else:
            self.close_connection = True
            self.reply(404)

    def do_PUT(self):
        try:
            if asset := ASSET_ROUTE.fullmatch(self.route):
                self.put_asset(asset[1])
            elif upload := UPLOAD_ROUTE.fullmatch(self.route):
                self.put_chunk(upload[1])
            elif self.route == "/_shared/workspace":
                payload = json.loads(self.rfile.read(self.body_size))
                workspace = payload["workspace"]
                revision = payload["revision"]
                if type(revision) is not int or not isinstance(workspace, dict) or not all(
                    isinstance(workspace.get(name), list) and all(isinstance(item, dict) for item in workspace[name])
                    for name in ("folders", "projects")
                ):
                    raise ValueError("invalid workspace")
                result = self.server.workspace.commit(revision, workspace)
                self.reply(409 if result is None else 200, json_bytes({"revision": result}))
            elif job := JOB_ROUTE.fullmatch(self.route):
                self.lease_job(job[1])
            else:
                self.close_connection = True
                self.reply(404)
        except (ValueError, TypeError, KeyError):
            self.close_connection = True
            self.reply(400, json_bytes({"error": "无法读取同步数据。"}))
        except OSError:
            self.close_connection = True
            self.reply(503, json_bytes({"error": "电脑暂时无法写入共享数据。"}))

    def bind_comfy(self):
        base = self.headers.get("X-Comfy-Base", "").strip()
        if not base and self.route == "/comfy/ws":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            base = query.get("__base", [""])[0]
        base = (base or self.server.comfy_base).rstrip("/")
        if self.managed_comfy:
            base = self.server.shared_comfy_base
        try:
            base = local_comfy(base)
            parsed = urllib.parse.urlsplit(base)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if (base != self.server.comfy_base and not self.managed_comfy and
                    port not in (8000, 8188, 8189) and not 18000 <= port <= 18999):
                raise ValueError("请在电脑端配置本机 ComfyUI 端口")
            self.comfy_ips = (parsed.hostname,)
        except ValueError as error:
            self.close_connection = True
            self.json_error(400, {"error": str(error)})
            return False
        for name in list(self.headers):
            if name.lower().startswith(("tailscale-", "x-forwarded-")) or name.lower() in (
                "cookie", "forwarded", "x-comfy-base",
            ):
                del self.headers[name]
        self.headers["X-Comfy-Base"] = base
        return True

    def open_comfy_http(self, request, timeout):
        def pin(connection_type):
            def factory(host, **options):
                connection = connection_type(host, **options)
                connection._create_connection = lambda address, *args, **kwargs: self.dial_comfy(address[1], *args, **kwargs)
                return connection
            return factory

        class PinnedHTTP(urllib.request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(pin(http.client.HTTPConnection), req)

        class PinnedHTTPS(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(pin(http.client.HTTPSConnection), req, context=self._context)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), ApiNoRedirect(), PinnedHTTP(), PinnedHTTPS())
        return opener.open(request, timeout=timeout)

    def open_comfy_socket(self, host, port, secure):
        upstream = self.dial_comfy(port, timeout=10)
        if not secure:
            return upstream
        try:
            return ssl.create_default_context().wrap_socket(upstream, server_hostname=host)
        except Exception:
            upstream.close()
            raise

    def dial_comfy(self, port, *args, **kwargs):
        last_error = None
        for address in self.comfy_ips:
            try:
                return socket.create_connection((address, port), *args, **kwargs)
            except OSError as error:
                last_error = error
        raise last_error or OSError("No ComfyUI address accepted.")

    def lease_job(self, job):
        payload = json.loads(self.rfile.read(self.body_size))
        client = payload.get("client", "")
        if not isinstance(client, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", client):
            raise ValueError("invalid client")
        shared = self.server.workspace
        with shared.lock:
            now = time.monotonic()
            shared.jobs = {key: lease for key, lease in shared.jobs.items() if lease[1] > now}
            existing = shared.jobs.get(job)
            if payload.get("release"):
                if existing and existing[0] == client:
                    shared.jobs.pop(job)
                granted = True
            else:
                granted = not existing or existing[0] == client
                if granted:
                    shared.jobs[job] = (client, now + 45)
        self.reply(204 if granted else 409)

    def asset_info(self):
        name = urllib.parse.unquote(self.headers.get("X-Canvas-Name", "素材"))[:512]
        mime = self.headers.get_content_type()
        kind = self.headers.get("X-Canvas-Kind", "")
        if kind not in ("image", "video", "audio") or not MEDIA_TYPE.fullmatch(mime) or not mime.startswith(kind + "/"):
            self.close_connection = True
            self.reply(415)
            return None
        return {"name": name, "mime": mime, "kind": kind}

    def put_chunk(self, key):
        meta = self.asset_info()
        if not meta:
            return
        header = UPLOAD_HEADER.fullmatch(self.headers.get("X-Canvas-Upload", ""))
        if not header:
            raise ValueError("invalid chunk header")
        manifest, size, start, digest = header.groups()
        total = int(size)
        if total > MEDIA_LIMIT:
            self.close_connection = True
            self.reply(413)
            return
        # Probes carry a single byte to accommodate gateways which strip
        # Content-Length on an empty PUT. All writes remain same-origin.
        offset = None if start is None else int(start)
        if offset is None:
            if self.body_size != 1:
                raise ValueError("invalid probe")
        elif (offset >= total or offset % UPLOAD_CHUNK or
              self.body_size != min(total - offset, UPLOAD_CHUNK)):
            raise ValueError("invalid chunk range")
        old_timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(60)
            chunk = self.rfile.read(self.body_size)
        finally:
            self.connection.settimeout(old_timeout)
        if len(chunk) != self.body_size:
            raise ValueError("incomplete chunk")
        if digest and hashlib.sha256(chunk).hexdigest() != digest:
            self.reply(422)
            return
        result = self.server.workspace.accept_chunk(key, meta, total, manifest, offset, chunk)
        if result is None:
            self.reply(422)
            return
        self.reply(200, json_bytes({"offset": result}))

    def put_asset(self, key):
        meta = self.asset_info()
        if not meta:
            return
        shared = self.server.workspace
        directory = shared.assets
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            pending = Path(stream.name)
            try:
                remaining = self.body_size
                while remaining:
                    chunk = self.rfile.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("incomplete asset")
                    stream.write(chunk)
                    remaining -= len(chunk)
                stream.close()
                with shared.upload_lock:
                    shared.publish_asset(key, pending, meta)
            finally:
                pending.unlink(missing_ok=True)
        self.reply(204)

    def get_asset(self, key):
        directory = self.server.workspace.assets
        with self.server.workspace.lock:
            try:
                meta = json.loads((directory / (key + ".json")).read_text(encoding="utf-8"))
                content = (directory / (key + ".bin")).open("rb")
            except FileNotFoundError:
                self.reply(404)
                return
        with content:
            stat = os.fstat(content.fileno())
            if meta["kind"] == "image" and urllib.parse.urlsplit(self.path).query == "preview=640":
                preview = self.server.workspace.preview(Path(content.name), stat)
                if preview:
                    mime, data = preview
                    self.reply(200, data, mime, {
                        "X-Canvas-Preview": "640", "X-Canvas-Kind": "image",
                        "X-Canvas-Name": urllib.parse.quote(meta["name"]),
                        "Content-Disposition": "attachment",
                        "Content-Security-Policy": "default-src 'none'; sandbox",
                    })
                    return
            self.send_response(200)
            self.send_header("Content-Type", meta["mime"])
            self.send_header("Content-Length", str(stat.st_size))
            self.send_header("X-Canvas-Name", urllib.parse.quote(meta["name"]))
            self.send_header("X-Canvas-Kind", meta["kind"])
            self.send_header("Content-Disposition", "attachment")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    shutil.copyfileobj(content, self.wfile, length=128 * 1024)
                except (ConnectionResetError, BrokenPipeError):
                    self.close_connection = True


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8125)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--comfy", default="http://127.0.0.1:8188")
    args = parser.parse_args()
    with MobileServer(args.port, args.data, args.comfy) as server:
        print(f"Mobile canvas on http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    run()
