"""Mobile entry for the shared Infinite Canvas workspace."""

import argparse
from dataclasses import dataclass, field, replace
from html import escape
import hmac
import http.client
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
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
from server import ApiNoRedirect, CanvasHandler, TAILSCALE_NETWORKS

if __package__:
    from .account_pages import central_mode as account_central_mode
    from .account_pages import is_account_route, serve_account
    from .accounts import AccountError, DESKTOP_EXCHANGE, EXCHANGE, PORTAL, SHARE_COOKIE
    from .central_account import api_call as central_api, configured_origin as central_origin
else:
    from mobile.account_pages import central_mode as account_central_mode
    from mobile.account_pages import is_account_route, serve_account
    from mobile.accounts import AccountError, DESKTOP_EXCHANGE, EXCHANGE, PORTAL, SHARE_COOKIE
    from mobile.central_account import api_call as central_api, configured_origin as central_origin

WORKSPACE_LIMIT = 32 * 1024 * 1024
MEDIA_LIMIT = 512 * 1024 * 1024
ASSET_ROUTE = re.compile(r"/_shared/assets/([A-Za-z0-9_-]{1,160})")
JOB_ROUTE = re.compile(r"/_shared/jobs/([A-Za-z0-9_-]{1,128})")
COMFY_READ = re.compile(r"/comfy/(?:system_stats|queue|view|ws|history/[A-Za-z0-9_-]{1,128}|object_info/[^/]+)")
COMFY_WRITE = {"/comfy/prompt", "/comfy/upload/image", "/comfy/interrupt", "/comfy/queue"}
MEDIA_TYPE = re.compile(r"(?:image|video|audio)/[A-Za-z0-9.+-]{1,60}")
FUNNEL_PREFIX = "/_canvas_funnel"
SHARE_LOGIN = "/_shared/sign-in"
CENTRAL_LOGIN = "/_shared/central-login"
LOGIN_ROUTES = (SHARE_LOGIN, CENTRAL_LOGIN)
SESSION_COOKIE = re.compile(r"(?:^|;\s*)" + SHARE_COOKIE + r"=([A-Za-z0-9_-]{1,100})(?=;|$)")
COMFY_PREFIX = re.compile(r"(?:/[A-Za-z0-9._~-]+)*/?")
LAN_NETWORKS = tuple(ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fd00::/8"))


@dataclass(frozen=True)
class PublicAccess:
    host: str
    code: str
    session: str
    managed_session: str = field(default_factory=lambda: secrets.token_urlsafe(32))


@dataclass(frozen=True)
class CanvasSession:
    share: str
    account: str
    portal: str
    generate: bool
    managed: bool
    expires: float
    checked_until: float
    central: bool = False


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


class Workspace:
    def __init__(self, data_root):
        self.lock = threading.Lock()
        self.jobs = {}
        self.assets = data_root / "assets"
        self.assets.mkdir(parents=True, exist_ok=True)
        self.path = data_root / "workspace.json"
        self.current = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {
            "revision": 0, "workspace": None
        }

    def commit(self, revision, workspace):
        with self.lock:
            if revision != self.current["revision"]:
                return None
            changed = {"revision": revision + 1, "workspace": workspace}
            atomic_write(self.path, json_bytes(changed))
            self.current = changed
            return changed["revision"]


class MobileServer(ThreadingHTTPServer):
    def __init__(self, port, data_root, comfy_base):
        self.settings_lock = threading.Lock()
        self.remote_clients = set()
        self.remote_access = ("", "")
        self.public_clients = set()
        self.public_access = None
        self.canvas_sessions = {}
        self.session_clients = {}
        self.accounts = None
        self.workspace = Workspace(data_root)
        self.comfy_base = comfy_base
        self.shared_comfy_base = comfy_base
        super().__init__(("127.0.0.1", port), MobileHandler)

    def set_remote_access(self, host="", owner=""):
        access = (host.lower(), owner.lower())
        with self.settings_lock:
            if access == self.remote_access:
                return
            self.remote_access = access
            self.disconnect(self.remote_clients)

    def set_public_access(self, access=None):
        with self.settings_lock:
            if access is self.public_access:
                return
            self.public_access = access
            self.canvas_sessions.clear()
            self.session_clients.clear()
            self.disconnect(self.public_clients)
        if self.accounts:
            self.accounts.set_origin("https://" + access.host if access else "")

    def reset_public_session(self):
        with self.settings_lock:
            if self.public_access:
                self.public_access = replace(self.public_access, session=secrets.token_urlsafe(32),
                                             managed_session=secrets.token_urlsafe(32))
                self.canvas_sessions.clear()
                self.session_clients.clear()
                self.disconnect(self.public_clients)

    def open_canvas_session(self, access, grant, managed):
        with self.settings_lock:
            if access is not self.public_access:
                return ""
            now = time.monotonic()
            self.canvas_sessions = {key: session for key, session in self.canvas_sessions.items() if session.expires > now}
            if len(self.canvas_sessions) >= 128:
                self.canvas_sessions.pop(next(iter(self.canvas_sessions)))
            token = secrets.token_urlsafe(32)
            share = grant.get("share", "")
            central = bool(grant.get("central"))
            self.canvas_sessions[token] = CanvasSession(share, grant.get("accountSession", ""),
                                                       grant["portal"], grant.get("generate", True),
                                                       bool(share or managed), now + 43200, now + 10, central)
            return token

    def revoke_sessions(self, identity, *, guest=False):
        with self.settings_lock:
            removed = {token for token, session in self.canvas_sessions.items()
                       if (session.share if guest else session.account) == identity}
            for token in removed:
                self.canvas_sessions.pop(token)
            connections = {connection for connection, token in self.session_clients.items() if token in removed}
            self.disconnect(connections)

    def authenticate_canvas_session(self, token, connection, access):
        now = time.monotonic()
        with self.settings_lock:
            session = self.canvas_sessions.get(token)
        if not session or session.expires <= now:
            return None
        if session.checked_until <= now:
            if not session.central:
                # 中央票据进门时已一次性核验并核销, 会话按本地有效期放行;
                # 撤销只影响新的进门申请 (与公网访问码会话语义一致)
                try:
                    if session.share:
                        self.accounts.check_guest(session.share)
                    else:
                        self.accounts.check_account_session(session.account)
                except AccountError as error:
                    if error.status == 401:
                        self.revoke_sessions(session.share or session.account, guest=bool(session.share))
                    return None
                except (OSError, sqlite3.Error):
                    return None
        with self.settings_lock:
            current = self.canvas_sessions.get(token)
            if not current or self.public_access is not access:
                return None
            if current.checked_until <= now:
                current = replace(current, checked_until=time.monotonic() + 10)
                self.canvas_sessions[token] = current
            self.session_clients[connection] = token
            return current

    @staticmethod
    def disconnect(clients):
        for connection in clients:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        clients.clear()

    def register_remote(self, connection, access):
        with self.settings_lock:
            if access != self.remote_access:
                return False
            self.remote_clients.add(connection)
            return True

    def unregister_remote(self, connection):
        with self.settings_lock:
            self.remote_clients.discard(connection)
            self.public_clients.discard(connection)
            self.session_clients.pop(connection, None)

    def register_public(self, connection, access):
        with self.settings_lock:
            if access is not self.public_access:
                return False
            self.public_clients.add(connection)
            self.session_clients.pop(connection, None)
            return True


class MobileHandler(CanvasHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def finish(self):
        self.server.unregister_remote(self.connection)
        super().finish()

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
        if getattr(self, "account_handoff", False):
            referrer = "strict-origin-when-cross-origin"
        else:
            referrer = "same-origin" if getattr(self, "public_request", None) else "no-referrer"
        self.send_header("Referrer-Policy", referrer)
        self.send_header("X-Frame-Options", "DENY")
        BaseHTTPRequestHandler.end_headers(self)

    def parse_request(self):
        self.public_request = None
        self.canvas_session = None
        self.guest = None
        self.managed_comfy = False
        self.account_handoff = False
        if not super().parse_request():
            return False
        target = urllib.parse.urlsplit(self.path)
        self.route = target.path
        port = self.server.server_port
        local_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host_values = self.headers.get_all("Host", [])
        host = host_values[0].lower() if len(host_values) == 1 else ""
        access = self.server.remote_access
        remote = bool(access[0]) and host == access[0]
        login = self.headers.get_all("Tailscale-User-Login", [])
        forwarded = self.headers.get_all("X-Forwarded-Host", [])
        funnel = self.route == FUNNEL_PREFIX or self.route.startswith(FUNNEL_PREFIX + "/")
        if funnel:
            self.route = self.route[len(FUNNEL_PREFIX):] or "/"
            self.path = self.route + ("?" + target.query if target.query else "")
            if not self.authorize_public(host, forwarded):
                return False
            remote = False
        local = host in local_hosts and not login and not forwarded
        authorized = remote and len(login) == 1 and hmac.compare_digest(
            login[0].lower().encode(), access[1].encode()
        )
        expected_origin = ("https://" if remote else "http://") + host
        origins = self.headers.get_all("Origin", [])
        same_origin = not origins or origins == [expected_origin]
        if not funnel and (self.client_address[0] != "127.0.0.1" or not (local or authorized) or not same_origin or
                           self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")):
            self.close_connection = True
            self.reply(403, "请用与电脑相同的 Tailscale 账号打开画布。".encode(), "text/plain; charset=utf-8")
            return False
        if remote and not self.server.register_remote(self.connection, access):
            self.close_connection = True
            self.reply(403)
            return False
        if self.command in ("POST", "PUT"):
            lengths = self.headers.get_all("Content-Length", [])
            maximum = MEDIA_LIMIT
            if self.route in LOGIN_ROUTES:
                maximum = 512
            elif funnel and is_account_route(self.route):
                maximum = 4096
            elif self.route == "/_shared/workspace":
                maximum = WORKSPACE_LIMIT
            asset_write = bool(ASSET_ROUTE.fullmatch(self.route))
            if (self.route.startswith("/_shared/") and not (funnel and self.route in LOGIN_ROUTES)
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

    def authorize_public(self, host, forwarded):
        access = self.server.public_access
        origins = self.headers.get_all("Origin", [])
        site = self.headers.get("Sec-Fetch-Site")
        landing = self.command in ("GET", "HEAD") and self.route in ("/", "/index.html")
        account = self.server.accounts and is_account_route(self.route)
        selection = account and self.command == "POST" and self.route in (EXCHANGE, DESKTOP_EXCHANGE)
        account_landing = account and self.command in ("GET", "HEAD") and self.route == PORTAL
        if (not access or self.client_address[0] != "127.0.0.1" or host != access.host or
                [value.lower() for value in forwarded] != [host] or
                self.headers.get_all("X-Forwarded-Proto") != ["https"] or
                (not selection and origins and origins != ["https://" + host]) or
                (not (landing or account_landing or selection) and site not in (None, "same-origin", "none")) or
                not self.server.register_public(self.connection, access)):
            self.close_connection = True
            self.reply(403)
            return False
        self.public_request = access
        if account or (self.command == "POST" and self.route in LOGIN_ROUTES):
            return True
        cookies = SESSION_COOKIE.findall("; ".join(self.headers.get_all("Cookie", [])))
        if len(cookies) == 1:
            if hmac.compare_digest(cookies[0], access.session):
                return True
            if hmac.compare_digest(cookies[0], access.managed_session):
                self.managed_comfy = True
                return True
            self.canvas_session = self.server.authenticate_canvas_session(cookies[0], self.connection, access)
            if self.canvas_session:
                self.managed_comfy = self.canvas_session.managed
                if not self.canvas_session.share:
                    return True
                self.guest = self.canvas_session
            if self.guest:
                allowed = (
                    not self.route.startswith(("/ark/", "/deepseek/")) and
                    (self.command != "POST" or not self.route.startswith("/comfy/") or
                     (self.guest.generate and self.route in ("/comfy/prompt", "/comfy/upload/image")))
                )
                if not allowed:
                    self.close_connection = True
                    self.reply(403, json_bytes({"error": "共享设备未授权此项生成或任务管理操作。"}))
                return allowed
        self.close_connection = True
        if landing:
            self.sign_in_page()
        else:
            self.reply(401, json_bytes({"error": "请打开共享网址并输入访问码。"}))
        return False

    def sign_in_page(self, invalid=False, account_error=""):
        # 整套账号系统已停用：进门页只保留访问码，不再渲染任何账号登录入口。
        message = '<p class="error" role="alert">访问码不正确。请复制电脑端当前的访问码。</p>' if invalid else ""
        body = f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录共享画布</title>
<style>
*{{box-sizing:border-box}} body{{margin:0;min-height:100svh;display:grid;place-items:center;padding:20px;
background:#181818;color:#f1f1f1;font:16px system-ui,sans-serif}}
main{{width:min(100%,380px);background:#222;border:1px solid #484848;border-radius:20px;padding:28px}}
h1{{margin:0 0 8px;font-size:24px}} h2{{margin:0 0 10px;font-size:17px}} p{{color:#bcbcbc;line-height:1.55;margin:0 0 18px}}
form{{display:grid;gap:8px;margin-bottom:8px}} label{{color:#bcbcbc;font-size:14px}}
input,button{{width:100%;min-height:44px;border-radius:9px;font:inherit}}
input{{border:1px solid #777;background:#141414;color:#fff;padding:10px}} button{{border:0;margin-top:6px;
background:#eee;color:#161616;font-weight:650;cursor:pointer}} .error{{color:#ffb7a1;margin:8px 0}}
.or{{text-align:center;color:#888;margin:16px 0}}
</style>
<main><h1>登录共享画布</h1>
<p>在电脑端打开「共享设置」，复制公网共享的访问码。</p>
<form action="{SHARE_LOGIN}" method="post"><label for="code">访问码</label>
<input id="code" name="code" type="password" autocomplete="off" autocapitalize="off" maxlength="64" required>
{message}<button type="submit">进入画布</button></form></main></html>
"""
        self.reply(401 if invalid else 200, body.encode("utf-8"), "text/html; charset=utf-8",
                   {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'"})

    def sign_in(self):
        access = self.public_request
        expected = "https://" + access.host
        if self.headers.get_all("Origin") != [expected] or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            self.close_connection = True
            self.reply(403)
            return
        try:
            supplied = urllib.parse.parse_qs(self.rfile.read(self.body_size).decode("utf-8", "replace"),
                                             max_num_fields=4)
        except ValueError:
            self.reply(400)
            return
        codes = supplied.get("code", [])
        if len(codes) != 1 or not hmac.compare_digest(codes[0].strip().encode(), access.code.encode()):
            self.sign_in_page(invalid=True)
            return
        self.enter_canvas("Strict")

    def central_sign_in(self):
        """中央账号登录: 拿账号密码向中央服务验证, 通过后建中央画布会话。"""
        access = self.public_request
        expected = "https://" + access.host
        if (not account_central_mode() or self.headers.get_all("Origin") != [expected]
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            self.close_connection = True
            self.reply(403)
            return
        try:
            supplied = urllib.parse.parse_qs(self.rfile.read(self.body_size).decode("utf-8", "replace"),
                                             max_num_fields=4)
        except ValueError:
            self.reply(400)
            return
        usernames, passwords = supplied.get("username", []), supplied.get("password", [])
        if len(usernames) != 1 or len(passwords) != 1:
            self.sign_in_page(account_error="请输入账号和密码。")
            return
        try:
            central_api(central_origin(), "/api/login",
                        {"username": usernames[0].strip(), "password": passwords[0]})
        except AccountError as error:
            if error.status in (401, 429):
                self.sign_in_page(account_error="账号或密码错误，请重试。")
            else:
                self.sign_in_page(account_error="中央账号服务暂时不可用，请稍后重试。")
            return
        except (OSError, ValueError):
            self.sign_in_page(account_error="无法连接中央账号服务，请稍后重试。")
            return
        # 与访问码模式保持一致: 完整画布权限(可生图), 不走托管 comfy
        grant = {"portal": expected, "central": True, "generate": True}
        self.enter_canvas("Strict", grant, managed=False)

    def enter_canvas(self, same_site, grant=None, managed=False):
        access = self.public_request
        if access is not self.server.public_access:
            self.close_connection = True
            self.reply(403)
            return
        if grant:
            token = self.server.open_canvas_session(access, grant, managed)
        elif managed:
            token = access.managed_session
        else:
            token = access.session
        if not token:
            self.reply(403)
            return
        cookie = f"{SHARE_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite={same_site}"
        self.reply(303, headers={"Location": "/", "Set-Cookie": cookie})

    def portal_link(self):
        if self.public_request and self.server.accounts:
            origin = self.canvas_session.portal if self.canvas_session else self.server.accounts.portal_origin()
            if origin:
                return escape(origin + PORTAL, quote=True)
        return ""

    def api_same_origin(self):
        # parse_request already checked the loopback or authenticated Serve origin.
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
        raw = raw.replace("</head>", resources + "\n</head>", 1)
        raw = re.sub(r'(<p id="coverVersion" class="cover-version">)版本\s+', r'\g<1>移动预览版 ', raw, count=1)
        raw = raw.replace("按项目独立保存，所有内容都留在你的电脑上。", "项目和素材保存在这台电脑，手机、平板和电脑同步编辑。", 1)
        # 整套账号系统已停用：封面不再渲染"切换电脑"私网账号入口。
        self.reply(200, raw.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        path = self.route
        if self.public_request and self.server.accounts and is_account_route(path):
            serve_account(self)
        elif path in ("/", "/index.html"):
            self.page()
        elif path == "/_shared/workspace":
            workspace = self.server.workspace.current
            if self.headers.get("If-None-Match") == f'"{workspace["revision"]}"':
                self.reply(304)
            else:
                self.reply(200, json_bytes(workspace))
        elif path == "/_shared/status":
            self.reply(200, json_bytes({"application": "infinite-canvas-mobile-v1",
                                        "comfyBase": self.server.shared_comfy_base if self.managed_comfy else self.server.comfy_base,
                                        "comfyManaged": self.managed_comfy,
                                        "guest": bool(self.guest),
                                        "publicHost": self.server.remote_access[0]}))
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
        if self.route in ("/", "/index.html", PORTAL) or ASSET_ROUTE.fullmatch(self.route):
            self.do_GET()
        else:
            self.reply(404)

    def do_POST(self):
        if self.public_request and self.server.accounts and is_account_route(self.route):
            serve_account(self)
        elif self.route == SHARE_LOGIN and self.public_request:
            self.sign_in()
        elif self.route == CENTRAL_LOGIN and self.public_request:
            self.central_sign_in()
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
            parsed = urllib.parse.urlsplit(base)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname or not port or parsed.username or parsed.password or
                    parsed.query or parsed.fragment or not COMFY_PREFIX.fullmatch(parsed.path) or
                    any(segment in (".", "..") for segment in parsed.path.split("/"))):
                raise ValueError("请填写有效的 ComfyUI 服务地址")
            addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
            self.comfy_ips = tuple(dict.fromkeys(record[4][0] for record in addresses if self.allowed_comfy_ip(
                ipaddress.ip_address(record[4][0]), port, parsed.scheme, base
            )))
            if not self.comfy_ips:
                raise ValueError("请使用 Tailscale、局域网地址或带 HTTPS 的公网服务地址")
        except (ValueError, UnicodeError) as error:
            self.close_connection = True
            self.json_error(400, {"error": str(error)})
            return False
        except OSError:
            self.close_connection = True
            self.json_error(502, {"error": "共享电脑无法解析这个 ComfyUI 地址"})
            return False
        for name in list(self.headers):
            if name.lower().startswith(("tailscale-", "x-forwarded-")) or name.lower() in (
                "cookie", "forwarded", "x-comfy-base",
            ):
                del self.headers[name]
        self.headers["X-Comfy-Base"] = base
        return True

    def allowed_comfy_ip(self, address, port, scheme, base):
        if getattr(address, "ipv4_mapped", None):
            address = address.ipv4_mapped
        if address.is_loopback:
            return (base == self.server.comfy_base or (self.managed_comfy and base == self.server.shared_comfy_base)
                    or port in (8000, 8188, 8189) or 18000 <= port <= 18999)
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            return False
        if any(address in network for network in TAILSCALE_NETWORKS + LAN_NETWORKS):
            return True
        return scheme == "https" and address.is_global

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

    def put_asset(self, key):
        directory = self.server.workspace.assets
        name = urllib.parse.unquote(self.headers.get("X-Canvas-Name", "素材"))[:512]
        mime = self.headers.get_content_type()
        kind = self.headers.get("X-Canvas-Kind", "")
        if kind not in ("image", "video", "audio") or not MEDIA_TYPE.fullmatch(mime) or not mime.startswith(kind + "/"):
            self.close_connection = True
            self.reply(415)
            return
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
                with self.server.workspace.lock:
                    atomic_write(directory / (key + ".json"), json_bytes({"name": name, "mime": mime, "kind": kind}))
                    pending.replace(directory / (key + ".bin"))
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
            self.send_response(200)
            self.send_header("Content-Type", meta["mime"])
            self.send_header("Content-Length", str(os.fstat(content.fileno()).st_size))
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
    parser.add_argument("--public-host", default=os.environ.get("CANVAS_MOBILE_PUBLIC_HOST", ""))
    parser.add_argument("--owner", default=os.environ.get("CANVAS_MOBILE_OWNER", ""))
    args = parser.parse_args()
    upstream = urllib.parse.urlsplit(args.comfy)
    if (upstream.scheme not in ("http", "https") or not upstream.hostname or upstream.username or upstream.password or
            not COMFY_PREFIX.fullmatch(upstream.path) or upstream.query or upstream.fragment):
        parser.error("--comfy needs an HTTP or HTTPS service URL, for example http://127.0.0.1:8188")
    if bool(args.public_host) != bool(args.owner):
        parser.error("both the Tailscale host and owner login are required for remote access")
    with MobileServer(args.port, args.data, args.comfy.rstrip("/")) as server:
        server.set_remote_access(args.public_host, args.owner)
        print(f"Mobile canvas on http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    run()
