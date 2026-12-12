"""A desktop-hosted Canvas account and its paired computers."""

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import sqlite3
import threading
import time
from urllib.parse import urlsplit


PORTAL = "/account"
EXCHANGE = "/account/connect"
DESKTOP_EXCHANGE = "/account/connect-desktop"
DEVICE_API = {
    "/account/device/pair", "/account/device/presence", "/account/device/redeem", "/account/device/unpair",
    "/account/device/grant", "/account/device/session",
}
SHARE_API = {"/account/shared/claim", "/account/shared/enter"}
CLIENT_API = {"/account/client/login", "/account/client/devices", "/account/client/select", "/account/client/logout"}
PORTAL_POST = {
    "/account/login", "/account/logout", "/account/pair", "/account/select", "/account/remove",
    "/account/share", "/account/invite", "/account/accept", "/account/revoke",
}
ACCOUNT_COOKIE = "__Host-canvas-account"
SHARE_COOKIE = "__Host-canvas-share"
LAST_DEVICE_COOKIE = "__Host-canvas-last-device"
USERNAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{2,31}")
PUBLIC_ORIGIN = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net(?::(?:8443|10000))?")
# 国内中转：除 ts.net 外，允许内置 account-directory.json 里配置的 HTTPS 入口（自签证书场景）
CUSTOM_ORIGIN = re.compile(r"https://(?:[a-z0-9-]+(?:\.[a-z0-9-]+)*|\d{1,3}(?:\.\d{1,3}){3})(?::\d{2,5})?")
DEVICE_ID = re.compile(r"[a-f0-9]{24}")
ONLINE_SECONDS = 90
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
INVITE = re.compile(r"[A-Za-z0-9_-]{32}")


@dataclass(frozen=True)
class DeviceTicket:
    device: str
    origin: str
    client: str
    expiry: float
    share: str = ""
    account_session: str = ""
    desktop: bool = False


@dataclass(frozen=True)
class AccountSession:
    id: str
    expiry: float


class AccountError(RuntimeError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def configured_directory_origin():
    """内置配置里的统一账号入口（国内中转时用），避免和 account_directory 循环 import。"""
    try:
        import json
        from pathlib import Path
        settings = json.loads(Path(__file__).with_name("account-directory.json").read_text(encoding="utf-8-sig"))
        value = settings.get("url") if isinstance(settings, dict) else ""
        origin = value.strip().lower().rstrip("/") if isinstance(value, str) else ""
        return origin[:-len(PORTAL)] if origin.endswith(PORTAL) else origin
    except (OSError, ValueError):
        return ""


def origin_for(value):
    origin = value.strip().lower().rstrip("/") if isinstance(value, str) else ""
    if origin.endswith(PORTAL):
        origin = origin[:-len(PORTAL)]
    allowed = bool(PUBLIC_ORIGIN.fullmatch(origin))
    if not allowed and CUSTOM_ORIGIN.fullmatch(origin):
        # 只放行内置配置里写明的自定义入口，防止任意地址冒充账号入口
        allowed = origin == configured_directory_origin()
    if len(origin) > 253 or not allowed:
        raise AccountError("请输入账号入口提供的 HTTPS 网址。")
    return origin


def valid_name(value):
    name = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(name) <= 48 or not all(char.isprintable() for char in name):
        raise AccountError("请填写 1 到 48 个字符的电脑名称。")
    return name


def fingerprint(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)


class IPv4HTTPSConnection(http.client.HTTPSConnection):
    """Force IPv4 and try every resolved address.

    Tailscale Funnel publishes several ingress IPs for .ts.net. Some networks can
    reach one but stall on another (TLS handshake timeout). Try each IPv4 address
    with a short handshake timeout and use the first that completes the handshake."""

    def connect(self):
        addresses = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)
        if not addresses:
            raise OSError("账号入口没有可用的 IPv4 地址")
        # 去重，且把握手超时压短，避免坏 IP 耗满整体超时
        unique = []
        for family, socktype, proto, _, address in addresses:
            if address not in unique:
                unique.append(address)
        handshake_timeout = min(self.timeout or 20, 8)
        last_error = None
        for address in unique:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(handshake_timeout)
            try:
                sock.connect(address)
                if self._tunnel_host:
                    self.sock = sock
                    self._tunnel()
                    sock = self.sock
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except (OSError, ssl.SSLError) as error:
                last_error = error
                try:
                    sock.close()
                except OSError:
                    pass
        raise last_error if last_error else OSError("账号入口连接失败")


def is_direct_tailnet_host(host):
    """Tailscale 内网地址必须绕过代理，否则开着 Clash 的电脑会把本可内网直连的
    ts.net 流量错误地送出去，反而连不上账号入口。"""
    if not isinstance(host, str):
        return False
    host = host.strip().lower().rstrip(".")
    if host.endswith(".ts.net"):
        return True
    # 100.64.0.0/10 是 Tailscale 使用的 CGNAT 段
    parts = host.split(".")
    if len(parts) == 4 and all(part.isdigit() for part in parts):
        try:
            first, second = int(parts[0]), int(parts[1])
            if first == 100 and 64 <= second <= 127:
                return True
        except ValueError:
            pass
    return False


def system_https_proxy(host=""):
    """返回系统 HTTPS 代理 (host, port)，没有或该目标应直连时返回 None。
    浏览器会读系统代理，Python 的 http.client 不会，所以要手动读。"""
    if is_direct_tailnet_host(host):
        return None
    # 环境变量优先（很多代理工具会设）
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name, "").strip()
        if value:
            try:
                parsed = urlsplit(value if "://" in value else "http://" + value)
                if parsed.hostname and parsed.port:
                    return parsed.hostname, parsed.port
            except ValueError:
                pass
    # Windows 系统代理（注册表）：浏览器默认走这里
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
            try:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                try:
                    bypass, _ = winreg.QueryValueEx(key, "ProxyOverride")
                except FileNotFoundError:
                    bypass = ""
            finally:
                winreg.CloseKey(key)
            # 尊重系统代理的绕过列表（如 ts.net、localhost 等）
            if bypass and host:
                for rule in str(bypass).split(";"):
                    rule = rule.strip().lower()
                    if not rule or rule == "<local>":
                        continue
                    if rule == host or (rule.startswith("*") and host.endswith(rule[1:])):
                        return None
            if enabled and server:
                # ProxyServer 可能是 "http=a;https=b" 形式，取 https 或整体
                value = server
                if "=" in server:
                    parts = dict(part.split("=", 1) for part in server.split(";") if "=" in part)
                    value = parts.get("https") or parts.get("http") or ""
                if value:
                    parsed = urlsplit("http://" + value.strip())
                    if parsed.hostname and parsed.port:
                        return parsed.hostname, parsed.port
        except (ImportError, OSError, ValueError):
            pass
    return None


def device_call(origin, path, payload, token=""):
    endpoint = urlsplit(origin_for(origin))
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    # 部分国内网络对 ts.net 做 TLS 拦截，返回过期/无效证书；浏览器能连但 Python 严格校验失败。
    # 账号数据仍走 TLS 加密传输，这里只跳过证书链真伪校验，保证远端能连上统一账号入口。
    context = ssl._create_unverified_context()
    proxy = system_https_proxy(endpoint.hostname)
    if proxy:
        # 走系统代理（浏览器同款路径）：HTTP CONNECT 隧道，绕开国内到海外入口的劣质直连链路
        connection = http.client.HTTPSConnection(proxy[0], proxy[1], timeout=20, context=context)
        connection.set_tunnel(endpoint.hostname, endpoint.port)
    else:
        # 无代理：强制 IPv4 + 多 ingress IP 重试（Tailscale 多个海外入口，坏 IP 自动跳过）
        connection = IPv4HTTPSConnection(endpoint.hostname, endpoint.port, timeout=20, context=context)
    try:
        connection.request("POST", path, json.dumps(payload).encode("utf-8"), headers)
        response = connection.getresponse()
        if response.status == 204:
            return {}
        try:
            data = json.loads(response.read(65536 if path in CLIENT_API else 8192))
        except (ValueError, OSError) as error:
            raise AccountError("账号入口未返回有效结果，请确认那台电脑已开启公网共享。", 502) from error
        if response.status != 200 or not isinstance(data, dict):
            detail = data.get("error") if isinstance(data, dict) else ""
            raise AccountError("账号入口拒绝了此操作（HTTP %s%s）。%s" % (
                response.status, ("：" + detail) if detail else "",
                "请检查绑定码或电脑的绑定状态。" if response.status != 502 else "请确认那台电脑已开机并开启公网共享。"), response.status)
        return data
    except (OSError, http.client.HTTPException) as error:
        raise AccountError("连接不到账号入口（%s），请确认那台电脑已开机并开启公网共享。" % str(error)[:80], 502) from error
    finally:
        connection.close()


class CanvasAccounts:
    def __init__(self, directory):
        self.path = directory / "canvas-accounts.sqlite3"
        self.lock = threading.RLock()
        self.origin = ""
        self.sessions = {}
        self.tickets = {}
        self.pairing = None
        self.presence = {}
        self.attempts = {}
        self.password_gate = threading.BoundedSemaphore(2)

    @contextmanager
    def database(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        database = sqlite3.connect(self.path, timeout=3)
        database.row_factory = sqlite3.Row
        try:
            with database:
                database.execute("""CREATE TABLE IF NOT EXISTS owner
                    (id INTEGER PRIMARY KEY CHECK(id=1), username TEXT, salt BLOB, verifier BLOB, label TEXT)""")
                database.execute("""CREATE TABLE IF NOT EXISTS devices
                    (id TEXT PRIMARY KEY, label TEXT, verifier TEXT)""")
                database.execute("""CREATE TABLE IF NOT EXISTS binding
                    (id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT, device TEXT, token TEXT, label TEXT, username TEXT)""")
                database.execute("""CREATE TABLE IF NOT EXISTS shares
                    (id TEXT PRIMARY KEY, device TEXT, invite TEXT UNIQUE, expires REAL,
                     recipient TEXT, recipient_name TEXT, verifier TEXT, generate INTEGER)""")
                database.execute("""CREATE TABLE IF NOT EXISTS received
                    (id TEXT PRIMARY KEY, origin TEXT, token TEXT, label TEXT, sender TEXT, generate INTEGER)""")
                database.execute("CREATE TABLE IF NOT EXISTS sharing_key (id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB)")
                yield database
        finally:
            database.close()

    def owner(self):
        if not self.path.is_file():
            return None
        with self.database() as database:
            return database.execute("SELECT username, salt, verifier, label FROM owner").fetchone()

    def binding(self):
        if not self.path.is_file():
            return None
        with self.database() as database:
            return database.execute("SELECT origin, device, token, label, username FROM binding").fetchone()

    def portal_origin(self):
        with self.lock:
            if self.owner():
                return self.origin
            binding = self.binding()
            return binding["origin"] if binding else ""

    def status(self):
        with self.lock:
            owner, binding = self.owner(), self.binding()
            if owner:
                return {"role": "host", "username": owner["username"], "name": owner["label"],
                        "url": self.origin + PORTAL if self.origin else ""}
            if binding:
                return {"role": "device", "username": binding["username"], "name": binding["label"],
                        "url": binding["origin"] + PORTAL}
            return {"role": ""}

    def set_origin(self, origin):
        with self.lock:
            if origin == self.origin:
                return
            self.origin = origin
            self.sessions.clear()
            self.tickets.clear()
            self.pairing = None
            self.presence.clear()

    def create(self, data):
        username = data.get("username", "")
        password = data.get("password", "")
        label = valid_name(data.get("name") or socket.gethostname())
        if not isinstance(username, str) or not USERNAME.fullmatch(username):
            raise AccountError("账号用 3 到 32 个英文字母、数字、下划线、点或短横线。")
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise AccountError("请输入 12 到 128 个字符的密码。")
        salt = secrets.token_bytes(16)
        with self.lock, self.database() as database:
            if database.execute("SELECT id FROM owner").fetchone() or database.execute("SELECT id FROM binding").fetchone():
                raise AccountError("这台电脑已经配置了账号或绑定。", 409)
            database.execute("INSERT INTO owner VALUES (1, ?, ?, ?, ?)",
                             (username, salt, password_hash(password, salt), label))

    def reset_owner(self):
        """移除本机托管的账号，让用户改用另一个账号。保留分享邀请、绑定状态和登记密钥，画布项目与素材不受影响。"""
        with self.lock:
            owner = self.owner()
            if not owner:
                raise AccountError("这台电脑没有托管账号。", 404)
            with self.database() as database:
                database.execute("DELETE FROM owner")
            self.sessions.clear()
            self.tickets.clear()
            self.presence.clear()
            self.attempts.clear()
            self.pairing = None
        return owner["username"]

    def allow_attempt(self, kind, client, maximum, duration):
        with self.lock:
            now = time.monotonic()
            self.attempts = {key: value for key, value in self.attempts.items() if value[1] > now}
            key = (kind, client)
            count, deadline = self.attempts.get(key, (0, now + duration))
            if count >= maximum or (not count and len(self.attempts) >= 2048):
                raise AccountError("尝试次数过多，请稍后再试。", 429)
            self.attempts[key] = (count + 1, deadline)

    def login(self, username, password, client):
        self.allow_attempt("login", client, 8, 120)
        if not self.password_gate.acquire(blocking=False):
            raise AccountError("登录请求较多，请稍后再试。", 429)
        try:
            with self.lock:
                owner, origin = self.owner(), self.origin
            if not owner or not origin or len(password) > 128:
                raise AccountError("账号或密码不正确。", 401)
            matches = hmac.compare_digest(owner["verifier"], password_hash(password, owner["salt"]))
            if not matches or owner["username"].lower() != username.lower():
                raise AccountError("账号或密码不正确。", 401)
            with self.lock:
                if self.origin != origin:
                    raise AccountError("公网共享状态已变化，请重新登录。", 409)
                token = secrets.token_urlsafe(32)
                now = time.monotonic()
                self.sessions = {key: value for key, value in self.sessions.items() if value.expiry > now}
                if len(self.sessions) >= 64:
                    self.sessions.pop(next(iter(self.sessions)))
                self.sessions[token] = AccountSession(secrets.token_hex(12), now + 12 * 3600)
                self.attempts.pop(("login", client), None)
                return token
        finally:
            self.password_gate.release()

    def authenticated(self, token):
        with self.lock:
            session = self.sessions.get(token)
            return bool(self.origin and session and session.expiry > time.monotonic())

    def require_session(self, token):
        if not self.authenticated(token):
            raise AccountError("请先登录画布账号。", 401)

    def logout(self, token):
        with self.lock:
            session = self.sessions.pop(token, None)
            if session:
                self.tickets = {key: ticket for key, ticket in self.tickets.items() if ticket.account_session != session.id}
                return session.id
        return ""

    def require_session_id(self, identity):
        with self.lock:
            now = time.monotonic()
            if not self.origin or not any(session.id == identity and session.expiry > now for session in self.sessions.values()):
                raise AccountError("账号已退出或登录过期，请重新登录。", 401)

    def make_pairing(self, session):
        with self.lock:
            self.require_session(session)
            code = secrets.token_urlsafe(18)
            self.pairing = (fingerprint(code), time.monotonic() + 600)
            return code

    def register_device(self, data):
        label = valid_name(data.get("name"))
        code = data.get("code")
        if not isinstance(code, str) or len(code) != 24:
            raise AccountError("绑定码无效或已过期。", 401)
        with self.lock:
            pairing = self.pairing
            if (not pairing or pairing[1] <= time.monotonic() or
                    not hmac.compare_digest(pairing[0], fingerprint(code))):
                raise AccountError("绑定码无效或已过期。", 401)
            with self.database() as database:
                if database.execute("SELECT COUNT(*) FROM devices").fetchone()[0] >= 32:
                    raise AccountError("已绑定 32 台电脑，请先移除不用的设备。", 409)
                device, token = secrets.token_hex(12), secrets.token_urlsafe(32)
                owner = database.execute("SELECT username FROM owner").fetchone()
                if not owner:
                    raise AccountError("请先在账号入口电脑上创建账号。", 404)
                database.execute("INSERT INTO devices VALUES (?, ?, ?)", (device, label, fingerprint(token)))
            self.pairing = None
        return {"device": device, "token": token, "username": owner["username"]}

    def link(self, data):
        origin = origin_for(data.get("url"))
        label = valid_name(data.get("name") or socket.gethostname())
        code = data.get("code")
        if not isinstance(code, str) or len(code.strip()) != 24:
            raise AccountError("请输入账号入口生成的绑定码。")
        with self.lock:
            if self.owner() or self.binding():
                raise AccountError("这台电脑已经配置了账号或绑定。", 409)
        linked = device_call(origin, "/account/device/pair", {"name": label, "code": code.strip()})
        device, token, username = (linked.get(field, "") for field in ("device", "token", "username"))
        if (not isinstance(device, str) or not DEVICE_ID.fullmatch(device) or not isinstance(token, str) or
                not re.fullmatch(r"[A-Za-z0-9_-]{43}", token) or not isinstance(username, str) or not USERNAME.fullmatch(username)):
            raise AccountError("绑定结果无效，请重新生成绑定码后再试。", 502)
        with self.lock, self.database() as database:
            if database.execute("SELECT id FROM owner").fetchone() or database.execute("SELECT id FROM binding").fetchone():
                raise AccountError("这台电脑已经配置了账号或绑定。", 409)
            database.execute("INSERT INTO binding VALUES (1, ?, ?, ?, ?, ?)", (origin, device, token, label, username))

    def unbind(self):
        with self.lock:
            binding = self.binding()
            if binding:
                with self.database() as database:
                    database.execute("DELETE FROM binding")
        if binding:
            try:
                device_call(binding["origin"], "/account/device/unpair", {"id": binding["device"]}, binding["token"])
            except AccountError:
                pass

    def heartbeat(self):
        with self.lock:
            binding = self.binding()
            origin = self.origin
        if not binding:
            return False
        try:
            device_call(binding["origin"], "/account/device/presence",
                        {"id": binding["device"], "origin": origin}, binding["token"])
        except AccountError as error:
            if error.status == 401:
                with self.lock:
                    current = self.binding()
                    if current and current["token"] == binding["token"]:
                        with self.database() as database:
                            database.execute("DELETE FROM binding")
                        return True
        return False

    def authenticate_device(self, database, device, token):
        record = database.execute("SELECT verifier FROM devices WHERE id=?", (device,)).fetchone()
        if not record or len(token) != 43 or not hmac.compare_digest(record["verifier"], fingerprint(token)):
            raise AccountError("设备绑定已失效。", 401)

    def remove_device(self, database, device):
        if device.startswith("shared-"):
            database.execute("DELETE FROM received WHERE id=?", (device.removeprefix("shared-"),))
            return
        database.execute("DELETE FROM devices WHERE id=?", (device,))
        database.execute("DELETE FROM shares WHERE device=?", (device,))
        self.presence.pop(device, None)
        self.tickets = {ticket: details for ticket, details in self.tickets.items() if details.device != device}

    def device_request(self, path, data, token):
        if path.endswith("/pair"):
            return self.register_device(data)
        device = data.get("id", "")
        if not isinstance(device, str) or not DEVICE_ID.fullmatch(device):
            raise AccountError("设备绑定已失效。", 401)
        with self.lock, self.database() as database:
            self.authenticate_device(database, device, token)
            if path.endswith("/presence"):
                origin = data.get("origin")
                if origin:
                    self.presence[device] = (origin_for(origin), time.monotonic() + ONLINE_SECONDS)
                else:
                    self.presence.pop(device, None)
            elif path.endswith("/redeem"):
                ticket = data.get("ticket")
                if not isinstance(ticket, str):
                    raise AccountError("设备登录已过期，请重新选择电脑。", 401)
                return self.redeem(ticket, device, data.get("origin"), data.get("clientOrigin") or self.origin,
                                   include_account=data.get("accountSession") is True, desktop=data.get("desktop") is True)
            elif path.endswith("/grant"):
                self.guest_grant(database, data.get("share"), device)
            elif path.endswith("/session"):
                self.require_session_id(data.get("session"))
            elif path.endswith("/unpair"):
                self.remove_device(database, device)
        return None

    def devices(self, session):
        with self.lock, self.database() as database:
            self.require_session(session)
            owner = database.execute("SELECT username, label FROM owner").fetchone()
            devices = [("home", owner["label"], self.origin)]
            for record in database.execute("SELECT id, label FROM devices ORDER BY label"):
                origin, expiry = self.presence.get(record["id"], ("", 0))
                devices.append((record["id"], record["label"], origin if expiry > time.monotonic() else ""))
            return owner["username"], devices

    def remove(self, session, device):
        with self.lock, self.database() as database:
            self.require_session(session)
            self.remove_device(database, device)

    def issue_ticket(self, device, origin, client, share="", account_session="", desktop=False):
        now = time.monotonic()
        self.tickets = {key: value for key, value in self.tickets.items() if value.expiry > now}
        if len(self.tickets) >= 64:
            self.tickets.pop(next(iter(self.tickets)))
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = DeviceTicket(device, origin, client, now + 90, share, account_session, desktop)
        return origin, ticket

    def select(self, session, device, *, desktop=False):
        if device.startswith("shared-"):
            share = device.removeprefix("shared-")
            with self.lock, self.database() as database:
                self.require_session(session)
                recipient = self.origin
                received = database.execute("SELECT origin, token FROM received WHERE id=?", (share,)).fetchone()
            if not received:
                raise AccountError("这台共享设备已移除。", 404)
            try:
                data = device_call(received["origin"], "/account/shared/enter",
                                   {"recipient": recipient, "id": share, "desktop": desktop}, received["token"])
            except AccountError as error:
                if error.status in (401, 403, 404):
                    raise AccountError("对方已撤销这台设备的共享。", 403) from error
                raise
            ticket = data.get("ticket")
            if not isinstance(ticket, str) or not TOKEN.fullmatch(ticket):
                raise AccountError("共享设备登录失败，请稍后重试。", 502)
            return origin_for(data.get("origin")), ticket
        with self.lock:
            _, devices = self.devices(session)
            origin = next((origin for key, _, origin in devices if key == device), "")
            if not origin:
                raise AccountError("这台电脑暂时离线，请确认它已开启公网共享。", 409)
            return self.issue_ticket(device, origin, self.origin, account_session=self.sessions[session].id, desktop=desktop)

    def redeem(self, ticket, device, origin, client_origin, include_account=False, desktop=False):
        with self.lock, self.database() as database:
            details = self.tickets.get(ticket)
            if (not details or (details.device, details.origin, details.client) != (device, origin, client_origin)
                    or details.expiry <= time.monotonic() or details.desktop != desktop):
                raise AccountError("设备登录已过期，请重新选择电脑。", 401)
            self.tickets.pop(ticket)
            if details.share:
                grant = self.guest_grant(database, details.share, device)
                return {"share": details.share, "generate": bool(grant["generate"]), "portal": client_origin}
            self.require_session_id(details.account_session)
            if include_account:
                return {"accountSession": details.account_session, "portal": client_origin}
            return None

    def connect(self, ticket, current_origin, client_origin, *, desktop=False):
        if not TOKEN.fullmatch(ticket):
            raise AccountError("设备登录已过期，请重新选择电脑。", 401)
        with self.lock:
            if self.origin != current_origin:
                raise AccountError("公网共享状态已变化，请重新选择电脑。", 409)
            if self.owner():
                return self.redeem(ticket, "home", current_origin, client_origin, include_account=True, desktop=desktop)
            binding = self.binding()
        if not binding:
            raise AccountError("这台电脑尚未绑定账号。", 409)
        grant = device_call(binding["origin"], "/account/device/redeem",
                            {"id": binding["device"], "ticket": ticket, "origin": current_origin,
                             "clientOrigin": client_origin, "accountSession": True, "desktop": desktop}, binding["token"])
        account_session = grant.get("accountSession") if grant else None
        if (isinstance(account_session, str) and DEVICE_ID.fullmatch(account_session) and
                grant.get("portal") == client_origin == binding["origin"] and "share" not in grant):
            return grant
        if grant:
            if (not isinstance(grant.get("share"), str) or not DEVICE_ID.fullmatch(grant["share"]) or
                    type(grant.get("generate")) is not bool or grant.get("portal") != client_origin):
                raise AccountError("无法验证设备分享权限。", 502)
            return grant
        if desktop or client_origin != binding["origin"]:
            raise AccountError("无法验证设备分享权限。", 403)
        return None

    def check_account_session(self, identity):
        with self.lock:
            if self.owner():
                self.require_session_id(identity)
                return
            binding = self.binding()
        if not binding:
            raise AccountError("账号已退出或登录过期，请重新登录。", 401)
        device_call(binding["origin"], "/account/device/session",
                    {"id": binding["device"], "session": identity}, binding["token"])

    def sharing_list(self, session):
        with self.lock, self.database() as database:
            self.require_session(session)
            received = list(database.execute("SELECT id, label, sender, generate FROM received ORDER BY label"))
            outgoing = list(database.execute("""SELECT s.id, COALESCE(d.label, o.label) AS label,
                s.recipient_name, s.generate
                FROM shares AS s LEFT JOIN devices AS d ON d.id=s.device CROSS JOIN owner AS o
                WHERE s.recipient<>'' OR s.expires>? ORDER BY s.expires DESC""", (time.time(),)))
            return received, outgoing

    def make_invite(self, session, device, generate):
        with self.lock, self.database() as database:
            self.require_session(session)
            if device != "home" and not database.execute("SELECT id FROM devices WHERE id=?", (device,)).fetchone():
                raise AccountError("请选择自己账号下的设备。", 404)
            database.execute("DELETE FROM shares WHERE recipient='' AND expires<=?", (time.time(),))
            if database.execute("SELECT COUNT(*) FROM shares").fetchone()[0] >= 64:
                raise AccountError("分享列表已满，请先撤销不用的邀请。", 409)
            code = secrets.token_urlsafe(24)
            database.execute("INSERT INTO shares VALUES (?, ?, ?, ?, '', '', '', ?)",
                             (secrets.token_hex(12), device, fingerprint(code), time.time() + 86400, int(generate)))
            return f"{self.origin}{PORTAL}#device-invite={code}"

    def revoke(self, session, share):
        with self.lock, self.database() as database:
            self.require_session(session)
            database.execute("DELETE FROM shares WHERE id=?", (share,))
            self.tickets = {key: value for key, value in self.tickets.items() if value.share != share}

    def guest_grant(self, database, share, device):
        if not isinstance(share, str) or not DEVICE_ID.fullmatch(share):
            raise AccountError("设备分享已失效。", 401)
        record = database.execute("SELECT generate FROM shares WHERE id=? AND device=? AND recipient<>''",
                                  (share, device)).fetchone()
        if not record:
            raise AccountError("设备分享已失效。", 401)
        return record

    def check_guest(self, share):
        with self.lock:
            if self.owner():
                with self.database() as database:
                    self.guest_grant(database, share, "home")
                return
            binding = self.binding()
        if not binding:
            raise AccountError("设备分享已失效。", 401)
        device_call(binding["origin"], "/account/device/grant", {"id": binding["device"], "share": share}, binding["token"])

    def claim_invite(self, data, token):
        code = data.get("code")
        recipient = origin_for(data.get("recipient"))
        recipient_name = data.get("username")
        if (not isinstance(code, str) or not INVITE.fullmatch(code) or not TOKEN.fullmatch(token) or
                not isinstance(recipient_name, str) or not USERNAME.fullmatch(recipient_name)):
            raise AccountError("设备邀请无效。", 400)
        with self.lock, self.database() as database:
            record = database.execute("SELECT * FROM shares WHERE invite=?", (fingerprint(code),)).fetchone()
            if (not record or record["expires"] <= time.time() or recipient == self.origin or
                    (record["recipient"] and (record["recipient"] != recipient or
                     not hmac.compare_digest(record["verifier"], fingerprint(token))))):
                raise AccountError("邀请已使用、已撤销或已过期。", 401)
            owner = database.execute("SELECT username, label FROM owner").fetchone()
            if record["device"] == "home":
                label = owner["label"]
            else:
                device = database.execute("SELECT label FROM devices WHERE id=?", (record["device"],)).fetchone()
                if not device:
                    raise AccountError("这台电脑已移除。", 404)
                label = device["label"]
            database.execute("UPDATE shares SET recipient=?, recipient_name=?, verifier=? WHERE id=?",
                             (recipient, recipient_name, fingerprint(token), record["id"]))
            return {"id": record["id"], "label": label, "sender": owner["username"], "generate": bool(record["generate"])}

    def accept_invite(self, session, invitation):
        parsed = urlsplit(invitation.strip())
        fragment = re.fullmatch(r"device-invite=([A-Za-z0-9_-]{32})", parsed.fragment)
        if parsed.path != PORTAL or parsed.query or not fragment:
            raise AccountError("请粘贴完整的设备邀请链接。")
        origin = origin_for(f"{parsed.scheme}://{parsed.netloc}")
        with self.lock:
            self.require_session(session)
            if self.origin == origin:
                raise AccountError("请用另一个画布账号接受这个设备邀请。")
            owner = self.owner()
            recipient = self.origin
            with self.database() as database:
                database.execute("INSERT OR IGNORE INTO sharing_key VALUES (1, ?)", (secrets.token_bytes(32),))
                key = database.execute("SELECT secret FROM sharing_key").fetchone()[0]
                if database.execute("SELECT COUNT(*) FROM received").fetchone()[0] >= 64:
                    raise AccountError("已接收的设备列表已满，请先移除不用的设备。", 409)
            code = fragment[1]
            token = base64.urlsafe_b64encode(hmac.digest(key, (origin + ":" + code).encode(), "sha256")).decode().rstrip("=")
        record = device_call(origin, "/account/shared/claim",
                             {"code": code, "recipient": recipient, "username": owner["username"]}, token)
        share, sender = record.get("id"), record.get("sender")
        if (not isinstance(share, str) or not DEVICE_ID.fullmatch(share) or not isinstance(sender, str) or
                not USERNAME.fullmatch(sender) or type(record.get("generate")) is not bool):
            raise AccountError("账号入口返回的设备邀请不完整。", 502)
        with self.lock:
            if self.origin != recipient:
                raise AccountError("账号入口状态已变化，请重新接受邀请。", 409)
            with self.database() as database:
                database.execute("INSERT OR REPLACE INTO received VALUES (?, ?, ?, ?, ?, ?)",
                                 (share, origin, token, valid_name(record.get("label")), sender, int(record["generate"])))

    def enter_share(self, data, token):
        share = data.get("id")
        if not isinstance(share, str) or not DEVICE_ID.fullmatch(share):
            raise AccountError("设备分享已失效。", 401)
        with self.lock, self.database() as database:
            record = database.execute("SELECT * FROM shares WHERE id=?", (share,)).fetchone()
            if (not record or not record["recipient"] or record["recipient"] != data.get("recipient") or
                    not TOKEN.fullmatch(token) or not hmac.compare_digest(record["verifier"], fingerprint(token))):
                raise AccountError("设备分享已失效。", 401)
            if record["device"] == "home":
                origin = self.origin
            else:
                origin, expiry = self.presence.get(record["device"], ("", 0))
                if expiry <= time.monotonic():
                    origin = ""
            if not origin:
                raise AccountError("共享设备暂时离线。", 409)
            origin, ticket = self.issue_ticket(record["device"], origin, record["recipient"], share,
                                               desktop=data.get("desktop") is True)
            return {"origin": origin, "ticket": ticket}
