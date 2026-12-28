#!/usr/bin/env python3
"""Serve the local canvas and its ComfyUI, Ark, and DeepSeek routes."""

import base64
import http.client
from collections import deque
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import hashlib
from pathlib import Path
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import canvas_harness
from canvas_transfer import TransferManager

# Uploads have their own lifecycle. No generation request is retried here.
TRANSFER_MANAGER = TransferManager()
TRANSFER_STARTS = {}
TRANSFER_LOCK = threading.Lock()

PORT = int(os.environ.get("CANVAS_PORT", "8123"))
DIRECTORY = os.path.dirname(os.path.abspath(__file__))
ARK_TASKS_URL = "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks"
ARK_MODELS_URL = "https://ark.cn-beijing.volces.com/api/v3/models"
ARK_IMAGES_URL = "https://ark.cn-beijing.volces.com/api/v3/images/generations"
ARK_MAX_BODY = 64 * 1024 * 1024
ARK_MAX_JSON = 2 * 1024 * 1024
ARK_MAX_IMAGE_JSON = 48 * 1024 * 1024
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODELS = ("deepseek-flash", "deepseek-v4-pro")
DEEPSEEK_MAX_BODY = 48 * 1024 * 1024
DEEPSEEK_MAX_IMAGE = 32 * 1024 * 1024
DEEPSEEK_MAX_STREAM = 8 * 1024 * 1024
DEEPSEEK_IMAGE_MIME = {
    "data:image/jpeg;base64": (b"\xff\xd8\xff",),
    "data:image/png;base64": (b"\x89PNG\r\n\x1a\n",),
    "data:image/gif;base64": (b"GIF87a", b"GIF89a"),
    "data:image/webp;base64": (b"RIFF",),
}
ARK_TASK_ROUTE = re.compile(r"/ark/video/tasks/([a-zA-Z0-9][a-zA-Z0-9_-]{0,127})(/video)?")
API_BEARER = re.compile(r"Bearer [A-Za-z0-9._~+/-]+=*", re.IGNORECASE)
ARK_VIDEO_HOST = re.compile(r"[a-z0-9-]+\.tos-cn-beijing\.volces\.com")
ARK_SEEDANCE_MODEL = re.compile(r"doubao-seedance-2-[0-9]+(?:-[a-z0-9]+)*-[0-9]{6}")
ARK_SEEDREAM_MODEL = re.compile(r"doubao-seedream-[45]-[0-9]+(?:-[a-z0-9]+)*-(?:[0-9]{6}|20[0-9]{6})")

# ---- tela 轻量 H3 引擎：同源代理 + 一键启动/停止 ----
TELA_DEFAULT_BASE = os.environ.get("TELA_BASE", "http://127.0.0.1:8765")
TELA_FOLDER = os.environ.get("TELA_FOLDER") or os.path.join(DIRECTORY, "tela-h3-lightweight")
TELA_CONFIG_FILE = os.path.join(DIRECTORY, "tela-config.json")
TELA_CHECKPOINT = "minimax-h3-fl2va-int4.safetensors"
TELA_QUANT_DEFAULT = "dit=w4a8,text=w4a8,vae-video-dec=int8"
TELA_VRAM = "8gb"
TELA_STATE = {"proc": None, "log": deque(maxlen=120), "last_error": ""}


def tela_load_config():
    """Read tela exe/folder/base/vram overrides written by the canvas UI."""
    cfg = {"exe": "", "folder": TELA_FOLDER, "base": TELA_DEFAULT_BASE, "vram": TELA_VRAM, "quant": TELA_QUANT_DEFAULT}
    try:
        with open(TELA_CONFIG_FILE, "r", encoding="utf-8") as fp:
            saved = json.load(fp)
        if isinstance(saved, dict):
            for key in ("exe", "folder", "base", "vram", "quant"):
                if isinstance(saved.get(key), str) and saved[key].strip():
                    cfg[key] = saved[key].strip()
    except (OSError, ValueError):
        pass
    try:
        cfg["base"] = local_comfy(cfg["base"])
    except ValueError:
        cfg["base"] = "http://127.0.0.1:8765"
    return cfg


def tela_resolve_paths(cfg):
    """Locate tela.exe and its package root.

    A custom ``exe`` (full path to tela.exe) takes priority so the bundle can be
    moved to another machine: the models/ffmpeg folders are found by walking up
    from the exe to the ancestor that contains a ``models`` directory. When no
    exe is set, fall back to the legacy ``folder/engine/bin/tela.exe`` layout.
    """
    exe_cfg = str(cfg.get("exe") or "").strip()
    if exe_cfg:
        exe = os.path.abspath(os.path.expandvars(os.path.expanduser(exe_cfg)))
        cur = os.path.dirname(exe)
        folder = os.path.dirname(os.path.dirname(os.path.dirname(exe)))
        for _ in range(6):
            if os.path.isdir(os.path.join(cur, "models")):
                folder = cur
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    else:
        folder = os.path.abspath(cfg["folder"])
        exe = os.path.join(folder, "engine", "bin", "tela.exe")
    ffmpeg = os.path.join(folder, "ffmpeg", "bin")
    models = os.path.join(folder, "models")
    return exe, folder, ffmpeg, models


def tela_quant_args(quant):
    """Translate 'dit=w4a8,text=w4a8,vae-video-dec=int8' into repeated --quant flags."""
    parts = [p.strip() for p in str(quant or "").split(",") if p.strip()]
    if not parts:
        parts = [p.strip() for p in TELA_QUANT_DEFAULT.split(",") if p.strip()]
    args = []
    for part in parts:
        args.extend(["--quant", part])
    return args


def tela_save_config(payload):
    cfg = tela_load_config()
    for key in ("exe", "folder", "base", "vram", "quant"):
        value = (payload or {}).get(key)
        if isinstance(value, str) and value.strip():
            cfg[key] = value.strip()
        elif key == "exe":
            cfg[key] = ""
    cfg["base"] = local_comfy(cfg["base"])
    with open(TELA_CONFIG_FILE, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, ensure_ascii=False, indent=2)
    return cfg


def tela_alive(base=None, ready=False):
    """Return True when the tela serve endpoint responds (and weights are ready when asked)."""
    root = (base or tela_load_config()["base"]).rstrip("/")
    # /health reports ready=true only after the 26GB weights finished loading.
    # Use it so the canvas never submits a job while tela is still warming up.
    for path, need_ready in (("/health", True), ("/v1/models", False)):
        if need_ready and not ready:
            continue
        try:
            req = urllib.request.Request(root + path, method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status >= 500:
                    continue
                if need_ready:
                    body = resp.read(4096).decode("utf-8", "ignore")
                    try:
                        return bool(json.loads(body).get("ready", True))
                    except ValueError:
                        return True
                return True
        except urllib.error.HTTPError:
            if not need_ready:
                return True  # endpoint answered (auth/shape differences are fine)
        except Exception:
            pass
    return False


def tela_start():
    """Launch tela.exe serve with the packaged offline model folder."""
    if tela_alive(ready=True):
        return {"ok": True, "status": "already-running"}
    cfg = tela_load_config()
    exe, folder, ffmpeg, models = tela_resolve_paths(cfg)
    if not os.path.isfile(exe):
        raise RuntimeError("找不到 tela.exe，请在画布 tela 设置里填写正确的「启动文件地址」或确认引擎文件夹路径")
    if not os.path.isdir(models):
        raise RuntimeError("找不到 models 模型目录，请确认「启动文件地址」位于完整的 tela 包内（与 models 同级）")
    env = os.environ.copy()
    env["TELA_MODELS"] = models
    env["PATH"] = ffmpeg + os.pathsep + env.get("PATH", "")
    args = [exe, "serve", "--checkpoint", TELA_CHECKPOINT] + tela_quant_args(cfg.get("quant")) + [
        "--vram-budget", cfg["vram"], "--listen", urllib.parse.urlsplit(cfg["base"]).netloc or "127.0.0.1:8765"
    ]
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(
        args, cwd=folder, env=env, creationflags=creationflags,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    TELA_STATE["proc"] = proc
    TELA_STATE["last_error"] = ""

    def reader():
        for line in iter(proc.stdout.readline, ""):
            TELA_STATE["log"].append(line.rstrip())
    threading.Thread(target=reader, daemon=True).start()
    # 等待权重真正就绪（最多 180 秒，加载 26GB 权重需要时间）
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if tela_alive(cfg["base"], ready=True):
            return {"ok": True, "status": "started", "pid": proc.pid}
        if proc.poll() is not None:
            detail = "".join(list(TELA_STATE["log"])[-8:])[:800] or ("exit code " + str(proc.returncode))
            TELA_STATE["last_error"] = detail
            raise RuntimeError("tela 引擎启动失败：" + detail)
        time.sleep(1.5)
    return {"ok": False, "status": "starting", "pid": proc.pid,
            "message": "引擎仍在加载权重，请稍后用「检查状态」确认"}


def tela_stop():
    proc = TELA_STATE.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    TELA_STATE["proc"] = None
    return {"ok": True, "status": "stopped"}


class ApiNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


API_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), ApiNoRedirect())
LOCAL_COMFY_ERROR = "仅支持本机 ComfyUI。远程使用请从国内共享入口选择电脑。"


def local_comfy(value):
    """Allow only unambiguous loopback URLs. Never resolve a remote hostname."""
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError(LOCAL_COMFY_ERROR)
    base = value.strip().rstrip("/")
    try:
        url = urllib.parse.urlsplit(base)
        if (not re.fullmatch(r"https?://(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::[0-9]{1,5})?(?:/[a-zA-Z0-9._~-]+)*", base)
                or url.port == 0 or any(p in (".", "..") for p in url.path.split("/"))):
            raise ValueError()
    except ValueError:
        raise ValueError(LOCAL_COMFY_ERROR) from None
    return base.replace("://localhost", "://127.0.0.1", 1)


def open_comfy_request(request, timeout):
    return API_HTTP.open(request, timeout=timeout)


class ApiProxyError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def api_upstream_error(error, authorization, provider):
    if 300 <= error.code < 400:
        return ApiProxyError(502, f"{provider}服务返回了意外的重定向。")
    try:
        payload = json.loads(error.read(ARK_MAX_JSON))
        details = payload.get("error") if isinstance(payload, dict) else None
    except (ValueError, OSError, http.client.HTTPException):
        details = None
    code = details.get("code") if isinstance(details, dict) else None
    message = details.get("message") if isinstance(details, dict) else None
    if not isinstance(message, str) or not message.strip():
        message = f"{provider}请求失败（HTTP {error.code}）。"
    else:
        message = message.replace(authorization.split(" ", 1)[1], "[已隐藏]")
        message = re.sub(r"data:[^,\s]{1,128};base64,[A-Za-z0-9+/=]+", "[参考素材]", message, flags=re.I)
    if not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", code):
        code = None
    return ApiProxyError(error.code, message[:500], code)


def deepseek_message_content(content, role, model):
    if isinstance(content, str) and content.strip():
        return content
    if role != "user" or not isinstance(content, list) or not content:
        raise ApiProxyError(400, "对话记录的格式无效。")
    parts = []
    for part in content:
        if not isinstance(part, dict):
            raise ApiProxyError(400, "对话附件的格式无效。")
        if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            parts.append({"type": "text", "text": part["text"]})
            continue
        image = part.get("image_url")
        if part.get("type") != "image_url" or not isinstance(image, dict) or not isinstance(image.get("url"), str):
            raise ApiProxyError(400, "对话附件的格式无效。")
        if model != "deepseek-flash":
            raise ApiProxyError(400, "请切换到 DeepSeek Flash 发送参考图。")
        url = image["url"]
        mime, _, encoded = url.partition(",")
        if mime not in DEEPSEEK_IMAGE_MIME or not encoded:
            raise ApiProxyError(400, "参考图需为 JPG、PNG、GIF 或 WebP。")
        if len(encoded) > ((DEEPSEEK_MAX_IMAGE + 2) // 3) * 4:
            raise ApiProxyError(413, "单张参考图不能超过 32 MB。")
        try:
            blob = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ApiProxyError(400, "参考图数据无效，请重新添加图片。") from None
        if len(blob) > DEEPSEEK_MAX_IMAGE:
            raise ApiProxyError(413, "单张参考图不能超过 32 MB。")
        if not blob.startswith(DEEPSEEK_IMAGE_MIME[mime]) or (mime == "data:image/webp;base64" and blob[8:12] != b"WEBP"):
            raise ApiProxyError(400, "参考图数据无效，请重新添加图片。")
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def ark_api_json(url, authorization, method="GET", data=None, *,
                 timeout=60, response_limit=ARK_MAX_JSON, preserve_body=False):
    headers = {"Authorization": authorization, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with API_HTTP.open(request, timeout=timeout) as response:
            raw = response.read(response_limit + 1)
            if len(raw) > response_limit:
                raise ApiProxyError(502, "方舟响应超过大小上限。")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ApiProxyError(502, "方舟返回了无效响应。")
            return response.status, raw if preserve_body else payload
    except urllib.error.HTTPError as error:
        with error:
            raise api_upstream_error(error, authorization, "方舟") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise ApiProxyError(502, "无法读取方舟响应，请检查网络后重试。") from None


def ark_visible_models(payload, model_pattern, domain, active_only=False):
    models = payload.get("data")
    if not isinstance(models, list):
        raise ApiProxyError(502, "方舟返回了无效的模型列表。")

    visible = []
    seen = set()
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if (not isinstance(model_id, str) or not model_pattern.fullmatch(model_id) or
                model_id in seen or model.get("domain") not in (None, "", domain)):
            continue
        if active_only and model.get("status") not in (None, "", "Published", "Retiring"):
            continue
        seen.add(model_id)
        entry = {"id": model_id}
        for field in ("name", "version", "domain", "status"):
            value = model.get(field)
            if isinstance(value, str) and value:
                entry[field] = value
        visible.append(entry)
    return {"data": visible}


def ark_video_url(payload):
    content = payload.get("content")
    link = content.get("video_url") if isinstance(content, dict) else None
    if payload.get("status") != "succeeded" or not isinstance(link, str) or not link:
        raise ApiProxyError(409, "方舟视频尚未就绪。")
    try:
        parsed = urllib.parse.urlsplit(link)
        if (parsed.scheme == "https" and ARK_VIDEO_HOST.fullmatch(parsed.hostname or "") and
                parsed.port in (None, 443) and parsed.username is None and parsed.password is None and
                not parsed.fragment and not any(ord(char) < 33 for char in link)):
            return link
    except ValueError:
        pass
    raise ApiProxyError(502, "方舟返回了无法验证的视频地址。")


class CanvasHandler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".mjs": "text/javascript"}
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        if not self.is_local_api():
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        super().end_headers()

    def is_local_api(self):
        return getattr(self, "path", "").startswith(("/ark/", "/deepseek/", "/_canvas/harness/", "/tela/", "/tela-control/", "/comfy/transfer/"))

    def log_request(self, code="-", size="-"):
        if not self.is_local_api():
            super().log_request(code, size)

    def do_OPTIONS(self):
        if self.is_local_api():
            self.api_reply(405, {"error": {"message": "此接口仅供同源画布调用。"}})
            return
        self.send_response(204)
        self.end_headers()

    def do_HEAD(self):
        if self.is_local_api():
            self.api_reply(405, {"error": {"message": "此接口不支持 HEAD 请求。"}})
        else:
            super().do_HEAD()

    def do_GET(self):
        if self.path.startswith("/ark/"):
            self.ark_proxy("GET")
        elif self.path.startswith("/deepseek/"):
            self.api_reply(405, {"error": {"message": "DeepSeek 对话使用 POST 请求。"}})
        elif self.path.startswith("/tela-control/"):
            self.tela_control("GET")
        elif self.path.startswith("/tela/"):
            self.tela_proxy("GET")
        elif self.path.startswith("/comfy/"):
            # WebSocket 升级请求走隧道代理（ComfyUI 拒绝跨端口 Origin）
            if self.headers.get("Upgrade", "").lower() == "websocket":
                self.ws_proxy()
            else:
                self.proxy("GET")
        else:
            super().do_GET()

    def ws_proxy(self):
        """Transparently tunnel a WebSocket between the browser and ComfyUI.
        ComfyUI rejects cross-origin WS (Origin header from :8123), so we strip
        Origin/Referer and forward raw bytes both ways."""
        base = self.headers.get("X-Comfy-Base", "").rstrip("/")
        if not base:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            base = (qs.get("__base") or ["http://127.0.0.1:8188"])[0]
        try:
            base = local_comfy(base)
        except ValueError:
            self.close_connection = True
            self.json_error(400, {"error": LOCAL_COMFY_ERROR})
            return
        u = urllib.parse.urlparse(base)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else 80)
        target_path = self.path[len("/comfy"):]  # e.g. /ws?clientId=xxx
        # WebSocket handshake can't send custom headers, so base may be in query.
        # Strip our helper params so ComfyUI only sees its own params.
        if "?" in target_path:
            tp, _, qs = target_path.partition("?")
            pairs = [(k, v) for k, v in urllib.parse.parse_qsl(qs) if k != "__base"]
            target_path = tp + ("?" + urllib.parse.urlencode(pairs) if pairs else "")
        target_path = u.path.rstrip("/") + target_path
        try:
            upstream = self.open_comfy_socket(host, port, u.scheme == "https")
        except Exception as err:
            self.json_error(502, {"error": "ws connect failed: " + str(err)})
            return
        key = self.headers.get("Sec-WebSocket-Key", "")
        version = self.headers.get("Sec-WebSocket-Version", "13")
        proto = self.headers.get("Sec-WebSocket-Protocol", "")
        req = (
            "GET " + target_path + " HTTP/1.1\r\n"
            "Host: " + (f"[{host}]" if ":" in host else host) + ":" + str(port) + "\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: " + key + "\r\n"
            "Sec-WebSocket-Version: " + version + "\r\n"
            + ("Sec-WebSocket-Protocol: " + proto + "\r\n" if proto else "")
            + "\r\n"
        )
        self.close_connection = True
        with upstream:
            try:
                upstream.sendall(req.encode("utf-8"))
                # Retain the upstream timeout until the HTTP upgrade is accepted.
                response = b""
                while b"\r\n\r\n" not in response:
                    chunk = upstream.recv(4096)
                    if not chunk:
                        break
                    response += chunk
                if response:
                    self.connection.sendall(response)
                head, separator, _ = response.partition(b"\r\n\r\n")
                status = head.split(b"\r\n", 1)[0].split()
                if separator and status[1:2] == [b"101"]:
                    upstream.settimeout(None)
                    self.connection.settimeout(None)
            except OSError:
                return

            def pump(src, dst):
                try:
                    while True:
                        data = src.recv(65536)
                        if not data:
                            break
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    # Wake both directions when either peer disconnects or stops accepting writes.
                    for endpoint in (src, dst):
                        try:
                            endpoint.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            browser_to_upstream = threading.Thread(
                target=pump, args=(self.connection, upstream), daemon=True
            )
            browser_to_upstream.start()
            pump(upstream, self.connection)
            browser_to_upstream.join(timeout=1)

    video_slot = threading.BoundedSemaphore(1)

    def compatible_video(self):
        self.close_connection = True
        if not self.api_same_origin() or self.headers.get("X-Canvas-Client") != "1":
            return self.api_reply(403, {"error": "请从本机画布打开"})
        sizes = self.headers.get_all("Content-Length", [])
        if len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,10}", sizes[0]) or not 0 < int(sizes[0]) <= 2**31:
            return self.api_reply(413, {"error": "自动转换支持最大 2 GB 的视频"})
        tools = Path(os.environ.get("LOCALAPPDATA", DIRECTORY)) / "InfiniteCanvas" / "tools"
        tela = Path(tela_resolve_paths(tela_load_config())[2])
        exe = next((str(p) for p in (tools / "ffmpeg.exe", tela / "ffmpeg.exe") if p.is_file()), None) or shutil.which("ffmpeg")
        if not exe:
            return self.api_reply(503, {"error": "未找到 FFmpeg，请安装后重试"})
        with self.video_slot, tempfile.TemporaryDirectory(prefix="canvas-video-") as folder:
            src, dst = Path(folder)/"input", Path(folder)/"preview.mp4"
            remaining = int(sizes[0])
            with src.open("wb") as f:
                while remaining:
                    chunk = self.rfile.read(min(remaining, 1024**2))
                    if not chunk:
                        return
                    f.write(chunk)
                    remaining -= len(chunk)
            try:
                subprocess.run([exe, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                    "-format_whitelist", "mov,matroska,webm,avi,flv,mpeg,mpegts,asf,hevc,h264,ogg",
                    "-i", str(src), "-map", "0:V:0", "-map", "0:a:0?", "-vf",
                    "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "18", "-pix_fmt", "yuv420p", "-threads", "4", "-c:a", "aac",
                    "-b:a", "192k", "-movflags", "+faststart", str(dst)], timeout=1800,
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                return self.api_reply(422, {"error": "视频转换失败，请检查原片和磁盘空间"})
            with dst.open("rb") as f:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(dst.stat().st_size))
                self.end_headers()
                shutil.copyfileobj(f, self.wfile)

    def do_POST(self):
        if self.path == "/_canvas/video-compatible":
            return self.compatible_video()
        if self.path.startswith("/_canvas/harness/"):
            self.harness_request()
        elif self.path.startswith("/comfy/transfer/"):
            self.comfy_transfer()
        elif self.path.startswith("/ark/"):
            self.ark_proxy("POST")
        elif self.path.startswith("/deepseek/"):
            self.deepseek_chat()
        elif self.path.startswith("/tela-control/"):
            self.tela_control("POST")
        elif self.path.startswith("/tela/"):
            self.tela_proxy("POST")
        elif self.path.startswith("/comfy/"):
            self.proxy("POST")
        else:
            super().do_POST()

    def comfy_transfer(self):
        """Start, poll or cancel uploads from the same browser tab and session."""
        action = urllib.parse.urlsplit(self.path).path.removeprefix("/comfy/transfer/")
        client = self.headers.get("X-Canvas-Transfer", "")
        if (not self.api_same_origin() or self.headers.get("X-Canvas-Client") != "1"
                or not re.fullmatch(r"[a-f0-9]{32}", client)):
            self.close_connection = True
            self.api_reply(403, {"error": "请从画布发起传输"})
            return
        scope = getattr(self, "relay_prefix", "")
        owner = hashlib.sha256(f"{id(self.server)}:{scope}:{client}".encode()).hexdigest()
        try:
            if action == "start":
                result = self.start_transfer(owner)
            elif action in ("status", "cancel"):
                body = json.loads(self.api_read_body("素材传输", 1024))
                if not isinstance(body, dict):
                    raise ValueError()
                if action == "cancel" and re.fullmatch(r"[a-f0-9]{32}", str(body.get("key", ""))):
                    # The browser may cancel before the response to start arrives.
                    key = (owner, body["key"])
                    with TRANSFER_LOCK:
                        entry = TRANSFER_STARTS.get(key)
                        if not entry and len(TRANSFER_STARTS) < 1024:
                            TRANSFER_STARTS[key] = (time.monotonic() + 120, None)
                    if not entry or entry[1] is None:
                        self.api_reply(200, {"state": "cancelled"})
                        return
                    body["id"] = entry[1]
                if not isinstance(body.get("id"), str):
                    raise ValueError()
                fn = TRANSFER_MANAGER.status if action == "status" else TRANSFER_MANAGER.cancel
                result = fn(owner, body["id"])
            else:
                raise ApiProxyError(404, "没有这项传输操作")
            self.api_reply(200, result)
        except ApiProxyError as error:
            self.close_connection = True
            self.api_reply(error.status, {"error": str(error)})
        except (KeyError, ValueError, TypeError, RuntimeError, OSError) as error:
            self.close_connection = True
            if isinstance(error, KeyError):
                self.api_reply(404, {"error": "传输记录已失效，请重新上传"})
            elif isinstance(error, (OSError, RuntimeError)):
                self.api_reply(503, {"error": "暂时无法接收素材，请检查可用磁盘空间或稍后重试"})
            else:
                self.api_reply(400, {"error": "请检查文件名、ComfyUI 地址及鉴权参数"})

    def start_transfer(self, owner):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"\d{1,12}", lengths[0]):
            raise ValueError()
        length = int(lengths[0])
        meta = json.loads(urllib.parse.unquote(self.headers.get("X-Canvas-File", "")))
        if not isinstance(meta, dict) or not all(isinstance(meta.get(k), str) for k in
                                                ("name", "mime", "query", "subfolder", "key", "asset")):
            raise ValueError()
        auth = meta.get("auth", {})
        if (not isinstance(auth, dict) or not all(isinstance(v, str) for v in auth.values())
                or not re.fullmatch(r"[a-f0-9]{32}", meta["key"])):
            raise ValueError()
        base = self.headers.get("X-Comfy-Base", "http://127.0.0.1:8188").rstrip("/")
        base = local_comfy(base)
        path, temporary = None, False
        if meta["asset"]:
            if length or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", meta["asset"]):
                raise ValueError()
            # Only shared workspace IDs are allowed, never a browser-supplied path.
            workspace = getattr(self.server, "workspace", None)
            if not workspace:
                mobile = getattr(getattr(self.server, "sharing", None), "server", None)
                workspace = getattr(mobile, "workspace", None)
            if not workspace:
                raise ApiProxyError(409, "共享服务暂不可用，请重新打开共享画布")
            path = workspace.assets / (meta["asset"] + ".bin")
            if not path.is_file() or path.is_symlink() or path.stat().st_size != meta.get("size"):
                raise ApiProxyError(409, "共享素材尚未同步完成，请重新同步")
        else:
            if not length or length != meta.get("size"):
                raise ValueError()
            # Stream the loopback body to disk instead of keeping entire videos in RAM.
            previous = self.connection.gettimeout()
            self.connection.settimeout(40)
            try:
                with tempfile.NamedTemporaryFile(prefix="canvas-input-", delete=False) as output:
                    path = Path(output.name)
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(256 * 1024, remaining))
                        if not chunk:
                            raise ApiProxyError(400, "素材传输中断")
                        output.write(chunk)
                        remaining -= len(chunk)
                temporary = True
            except (OSError, ApiProxyError):
                if path:
                    path.unlink(missing_ok=True)
                raise
            finally:
                self.connection.settimeout(previous)
        try:
            # An acknowledgement may be lost after start. Reuse the original task.
            key = (owner, meta["key"])
            with TRANSFER_LOCK:
                now = time.monotonic()
                for old, (expires, _) in list(TRANSFER_STARTS.items()):
                    if expires < now:
                        TRANSFER_STARTS.pop(old, None)
                if key in TRANSFER_STARTS:
                    if TRANSFER_STARTS[key][1] is None:
                        raise ApiProxyError(409, "已取消上传")
                    return TRANSFER_MANAGER.status(owner, TRANSFER_STARTS[key][1])
                result = TRANSFER_MANAGER.start(owner, base, auth, path, meta["name"], meta["mime"],
                                                cleanup=temporary, ips=getattr(self, "comfy_ips", None),
                                                query=meta["query"], subfolder=meta["subfolder"])
                temporary = False
                TRANSFER_STARTS[key] = (now + 300, result["id"])
                return result
        finally:
            if temporary:
                path.unlink(missing_ok=True)

    def do_DELETE(self):
        if self.path.startswith("/tela/"):
            self.tela_proxy("DELETE")
        else:
            self.send_response(405)
            self.end_headers()

    def api_authorization(self, provider):
        if not self.api_same_origin():
            raise ApiProxyError(403, f"{provider}接口仅供本机同源画布调用。")
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or len(auth[0]) > 2048 or not API_BEARER.fullmatch(auth[0]):
            raise ApiProxyError(401, f"请在画布中填写有效的 {provider} API Key。")
        return auth[0]

    def api_same_origin(self):
        port = self.server.server_address[1]
        suffix = "" if port == 80 else ":" + str(port)
        hosts = ("localhost" + suffix, "127.0.0.1" + suffix)
        host = self.headers.get_all("Host", [])
        origin = self.headers.get_all("Origin", [])
        site = self.headers.get("Sec-Fetch-Site")
        return (self.client_address[0] == "127.0.0.1" and len(host) == 1 and host[0].lower() in hosts and
                (not origin or (len(origin) == 1 and origin[0].lower() == "http://" + host[0].lower())) and
                site in (None, "same-origin"))

    def api_read_body(self, provider, limit):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise ApiProxyError(400, f"{provider}请求缺少有效的内容长度。")
        length = int(lengths[0])
        if length > limit:
            raise ApiProxyError(413, f"{provider}请求过大，请减少输入内容。")
        if not length or self.headers.get_content_type() != "application/json":
            raise ApiProxyError(400, f"{provider}请求需要 JSON 内容。")
        timeout = self.connection.gettimeout()
        try:
            self.connection.settimeout(30)
            body = self.rfile.read(length)
        except OSError:
            raise ApiProxyError(408, f"读取{provider}请求超时。") from None
        finally:
            self.connection.settimeout(timeout)
        if len(body) != length:
            raise ApiProxyError(400, f"{provider}请求内容不完整。")
        return body

    def api_reply(self, status, payload):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except OSError:
                self.close_connection = True

    def ark_download(self, payload):
        url = ark_video_url(payload)
        request = urllib.request.Request(url, headers={"Accept": "video/*, application/octet-stream"})
        try:
            response = API_HTTP.open(request, timeout=90)
        except urllib.error.HTTPError as error:
            with error:
                raise ApiProxyError(502, "方舟视频下载失败或链接已过期。") from None
        except (OSError, ValueError, http.client.HTTPException):
            raise ApiProxyError(502, "无法下载方舟视频，请检查网络后重试。") from None
        with response:
            content_type = response.headers.get_content_type()
            if response.status != 200 or not (content_type.startswith("video/") or content_type == "application/octet-stream"):
                raise ApiProxyError(502, "方舟下载地址没有返回视频文件。")
            if content_type == "application/octet-stream":
                content_type = "video/quicktime" if payload.get("output_format") == "mov" else "video/mp4"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            length = response.headers.get("Content-Length", "")
            if re.fullmatch(r"[0-9]{1,18}", length):
                self.send_header("Content-Length", length)
            self.end_headers()
            try:
                shutil.copyfileobj(response, self.wfile, length=1024 * 1024)
            except (OSError, http.client.HTTPException):
                self.close_connection = True

    def ark_proxy(self, method):
        try:
            auth = self.api_authorization("方舟")
            if method == "POST" and self.path == "/ark/video/tasks":
                status, payload = ark_api_json(ARK_TASKS_URL, auth, method, self.api_read_body("方舟", ARK_MAX_BODY))
                self.api_reply(status, payload)
                return
            if method == "GET" and self.path == "/ark/video/check":
                ark_api_json(ARK_TASKS_URL + "?page_size=1", auth)
                self.api_reply(200, {"ok": True})
                return
            if method == "GET" and self.path == "/ark/video/models":
                status, payload = ark_api_json(ARK_MODELS_URL, auth)
                self.api_reply(status, ark_visible_models(payload, ARK_SEEDANCE_MODEL, "VideoGeneration"))
                return
            if method == "GET" and self.path == "/ark/image/models":
                status, payload = ark_api_json(ARK_MODELS_URL, auth)
                self.api_reply(status, ark_visible_models(payload, ARK_SEEDREAM_MODEL, "ImageGeneration", active_only=True))
                return
            if method == "POST" and self.path == "/ark/image/generate":
                status, payload = ark_api_json(
                    ARK_IMAGES_URL, auth, method, self.api_read_body("方舟", ARK_MAX_BODY),
                    timeout=240, response_limit=ARK_MAX_IMAGE_JSON, preserve_body=True,
                )
                self.api_reply(status, payload)
                return
            route = ARK_TASK_ROUTE.fullmatch(self.path)
            if method == "GET" and route:
                status, payload = ark_api_json(ARK_TASKS_URL + "/" + route[1], auth)
                if route[2]:
                    self.ark_download(payload)
                else:
                    self.api_reply(status, payload)
                return
            raise ApiProxyError(404, "找不到该方舟接口。")
        except ApiProxyError as error:
            details = {"message": str(error)}
            if error.code:
                details["code"] = error.code
            self.api_reply(error.status, {"error": details})

    def harness_request(self):
        self.close_connection = True
        started = False

        def packet(data):
            line = ": waiting" if data is None else "data: " + json.dumps(data, ensure_ascii=False)
            self.wfile.write((line + "\n\n").encode("utf-8"))
            self.wfile.flush()

        def emit(text):
            if isinstance(text, dict):
                for index, skill in enumerate(payload.get("skills", [])):
                    if text.get("loaded") == f"canvas-{index+1}":
                        packet({"canvas_skill": skill["name"]})
                return
            packet(None if text is None else {"choices": [{"delta": {"content": text}}]})

        try:
            if (not self.api_same_origin() or not self.headers.get("Origin")
                    or self.headers.get("X-Canvas-Harness") != "1"):
                raise ApiProxyError(403, "仅本机画布可使用 Harness。")
            if self.path == "/_canvas/harness/status":
                try:
                    canvas_harness.runtime()
                    ready = True
                except ValueError:
                    ready = False
                self.api_reply(200, {"ready": ready, "version": canvas_harness.VERSION})
                return
            if self.path != "/_canvas/harness/chat":
                raise ApiProxyError(404, "找不到该 Harness 接口。")
            auth = self.api_authorization("DeepSeek")
            try:
                payload = json.loads(self.api_read_body("DeepSeek Harness", 2 * 1024 * 1024))
            except (ValueError, RecursionError):
                raise ApiProxyError(400, "请检查对话内容。") from None
            messages = payload.get("messages") if isinstance(payload, dict) else None
            if not isinstance(messages, list) or len(messages) % 2 != 1:
                raise ApiProxyError(400, "请填写要发送的消息。")
            turns = []
            for i, item in enumerate(messages):
                role = "assistant" if i % 2 else "user"
                if (not isinstance(item, dict) or item.get("role") != role
                        or not isinstance(item.get("content"), str) or not item["content"].strip()):
                    raise ApiProxyError(400, "Harness 仅支持文本，请用 Flash 处理含图对话。")
                turns.append(dict(role=role, content=item["content"]))
            payload["messages"] = turns
            canvas_harness.options(payload)
            canvas_harness.runtime()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            started = True
            canvas_harness.run(payload, auth.split(" ", 1)[1], emit)
            self.wfile.write(b"data: [DONE]\n\n")
        except (ApiProxyError, ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
            if isinstance(error, ConnectionError):
                return
            message = str(error) if isinstance(error, (ApiProxyError, ValueError)) else "本机 Harness 运行失败，请检查安装。"
            result = {"error": {"message": message}}
            if started:
                try:
                    packet(result)
                except OSError:
                    pass
            else:
                self.api_reply(getattr(error, "status", 400), result)

    def deepseek_chat(self):
        try:
            auth = self.api_authorization("DeepSeek")
            if self.path != "/deepseek/chat":
                raise ApiProxyError(404, "找不到该 DeepSeek 接口。")
            try:
                payload = json.loads(self.api_read_body("DeepSeek", DEEPSEEK_MAX_BODY))
            except (ValueError, RecursionError):
                raise ApiProxyError(400, "DeepSeek 对话需要有效的 JSON。") from None
            if not isinstance(payload, dict) or payload.get("model") not in DEEPSEEK_MODELS:
                raise ApiProxyError(400, "请选择支持的 DeepSeek 模型。")
            messages = payload.get("messages")
            if not isinstance(messages, list) or len(messages) % 2 != 1:
                raise ApiProxyError(400, "请填写要发送的消息。")
            conversation = []
            for index, message in enumerate(messages):
                role = "assistant" if index % 2 else "user"
                if not isinstance(message, dict) or message.get("role") != role:
                    raise ApiProxyError(400, "对话记录的格式无效。")
                content = deepseek_message_content(message.get("content"), role, payload["model"])
                conversation.append({"role": role, "content": content})
            body = json.dumps({
                "model": payload["model"], "messages": conversation, "stream": True,
                "thinking": {"type": "disabled"}, "max_tokens": 8192,
            }, separators=(",", ":")).encode("utf-8")
            if len(body) > DEEPSEEK_MAX_BODY:
                raise ApiProxyError(413, "对话和图片超过 DeepSeek 请求大小上限，请减少图片或新建对话。")
            request = urllib.request.Request(DEEPSEEK_URL, data=body, method="POST", headers={
                "Authorization": auth, "Content-Type": "application/json", "Accept": "text/event-stream",
            })
            try:
                with API_HTTP.open(request, timeout=90) as response:
                    if response.headers.get_content_type() != "text/event-stream":
                        raise ApiProxyError(502, "DeepSeek 返回了无法读取的对话响应。")
                    self.deepseek_stream(response)
            except urllib.error.HTTPError as error:
                with error:
                    raise api_upstream_error(error, auth, "DeepSeek ") from None
            except (OSError, ValueError, http.client.HTTPException):
                raise ApiProxyError(502, "无法连接 DeepSeek，请检查网络后重试。") from None
        except ApiProxyError as error:
            self.api_reply(error.status, {"error": {"message": str(error)}})

    def deepseek_stream(self, response):
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            remaining = DEEPSEEK_MAX_STREAM
            while remaining > 0:
                line = response.readline(min(128 * 1024, remaining) + 1)
                if not line or len(line) > min(128 * 1024, remaining):
                    return
                self.wfile.write(line)
                if line.rstrip(b"\r\n") == b"data: [DONE]":
                    self.wfile.write(b"\n")
                    return
                remaining -= len(line)
        except (OSError, http.client.HTTPException):
            pass

    def tela_proxy(self, method):
        """Forward /tela/* to the local tela serve (OpenAI-compatible /v1/*)."""
        if not self.api_same_origin():
            self.json_error(403, {"error": {"message": "tela 接口仅供本机同源画布调用。"}})
            return
        base = tela_load_config()["base"].rstrip("/")
        if not base.startswith(("http://", "https://")):
            self.json_error(400, {"error": "tela base must start with http:// or https://"})
            return
        target_path = self.path[len("/tela"):]
        url = base + target_path
        # 视频内容下载走流式转发并支持 Range，便于前端分段取回
        stream_media = method == "GET" and "/content" in target_path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        skip = {"host", "content-length", "connection", "accept-encoding", "origin", "referer"}
        headers = {}
        for name, value in self.headers.items():
            if name.lower() not in skip and value:
                headers[name] = value
        if body is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self.open_comfy_http(req, timeout=60 if stream_media else 600) as resp:
                if stream_media:
                    self.stream_comfy_media(resp)
                    return
                data = resp.read()
                self.send_response(resp.status)
                content_type = resp.headers.get("Content-Type")
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(data)
        except urllib.error.HTTPError as err:
            data = err.read()
            self.send_response(err.code)
            self.send_header("Content-Type", err.headers.get("Content-Type", "application/json; charset=utf-8"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as err:
            self.json_error(502, {"error": "tela 服务不可用：" + str(err)})

    def tela_control(self, method):
        """Status / start / stop / config for the bundled tela engine."""
        if not self.api_same_origin():
            self.json_error(403, {"error": {"message": "tela 接口仅供本机同源画布调用。"}})
            return
        path = urllib.parse.urlsplit(self.path).path
        action = path[len("/tela-control/"):].rstrip("/")
        try:
            if method == "GET" and action == "status":
                cfg = tela_load_config()
                proc = TELA_STATE.get("proc")
                ready = tela_alive(cfg["base"], ready=True)
                up = ready or tela_alive(cfg["base"])
                payload = {
                    "running": ready,
                    "starting": bool(proc is not None and proc.poll() is None and not ready) or bool(up and not ready),
                    "pid": proc.pid if (proc is not None and proc.poll() is None) else None,
                    "config": cfg,
                    "lastError": TELA_STATE.get("last_error", ""),
                    "log": list(TELA_STATE["log"])[-12:],
                }
                self.api_reply(200, payload)
                return
            if method == "POST" and action == "config":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    payload = {}
                cfg = tela_save_config(payload)
                self.api_reply(200, {"ok": True, "config": cfg})
                return
            if method == "POST" and action == "start":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    payload = {}
                if any(k in payload for k in ("folder", "base", "vram", "quant")):
                    tela_save_config(payload)
                self.api_reply(200, tela_start())
                return
            if method == "POST" and action == "stop":
                self.api_reply(200, tela_stop())
                return
            self.json_error(404, {"error": "unknown tela-control action: " + action})
        except Exception as err:
            self.json_error(500, {"error": str(err)})

    def proxy(self, method):
        base = self.headers.get("X-Comfy-Base", "http://127.0.0.1:8188").rstrip("/")
        try:
            base = local_comfy(base)
        except ValueError:
            self.close_connection = True
            self.json_error(400, {"error": LOCAL_COMFY_ERROR})
            return

        target_path = self.path[len("/comfy"):]
        url = base + target_path
        stream_media = method == "GET" and target_path.split("?", 1)[0] == "/view"
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        skip_headers = {"host", "content-length", "connection", "accept-encoding", "x-comfy-base", "origin", "referer"}
        headers = {}
        for name, value in self.headers.items():
            if name.lower() not in skip_headers and value:
                headers[name] = value
        if method == "POST" and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            check = target_path.split("?", 1)[0] == "/system_stats"
            with self.open_comfy_http(req, timeout=55 if stream_media else 10 if check else 300) as resp:
                if stream_media:
                    self.stream_comfy_media(resp)
                    return
                data = resp.read()
                self.send_response(resp.status)
                content_type = resp.headers.get("Content-Type")
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if method != "HEAD":
                    self.wfile.write(data)
        except urllib.error.HTTPError as err:
            data = err.read()
            self.send_response(err.code)
            self.send_header("Content-Type", err.headers.get("Content-Type", "application/json; charset=utf-8"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as err:
            self.json_error(502, {"error": str(err)})

    def open_comfy_http(self, request, timeout):
        return open_comfy_request(request, timeout)

    def open_comfy_socket(self, host, port, secure):
        upstream = socket.create_connection((host, port), timeout=10)
        if not secure:
            return upstream
        try:
            return ssl.create_default_context().wrap_socket(upstream, server_hostname=host)
        except Exception:
            upstream.close()
            raise

    def stream_comfy_media(self, response):
        self.send_response(response.status)
        for header in ("Content-Type", "Content-Length", "Content-Range",
                       "Accept-Ranges", "ETag", "Last-Modified"):
            value = response.headers.get(header)
            if value is not None:
                self.send_header(header, value)
        try:
            self.end_headers()
            while chunk := response.read1(64 * 1024):
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            # Headers already sent. Closing lets the client resume at the bytes it received.
            self.close_connection = True

    def json_error(self, status, payload):
        import json
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), CanvasHandler)
    print("Canvas running at http://localhost:%d/index.html" % PORT)
    print("ComfyUI proxy: /comfy/<endpoint>  (header X-Comfy-Base)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
