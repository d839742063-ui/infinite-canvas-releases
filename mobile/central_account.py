"""中央账号客户端（阶段二第一步：本机作为第一台设备接入）。

独立于老的 ts.net 账号体系（accounts.py / desktop_account.py），只跟云端
中央账号服务（central/server.py）对话。老体系原样保留作回退。

对外接口与 desktop_account.DesktopAccount 一致：read() / change() / state()，
便于 launcher 与账号面板无缝切换。
"""

import http.client
import json
import re
from pathlib import Path
import socket
import ssl
import threading
from urllib.parse import urlsplit

from .accounts import AccountError, TOKEN, USERNAME

DEFAULT_ORIGIN = "https://124-221-78-91.sslip.io:8443"
DEVICE_KEY = re.compile(r"[A-Za-z0-9_-]{16,64}")
ONLINE_SECONDS = 300


def configured_origin():
    """ reading central-account.json next to this file; fall back to built-in URL. """
    try:
        settings = json.loads(Path(__file__).with_name("central-account.json").read_text(encoding="utf-8-sig"))
        value = settings.get("url") if isinstance(settings, dict) else ""
        value = value.strip().lower().rstrip("/") if isinstance(value, str) else ""
        if value.startswith("https://") and len(value) <= 253:
            return value
    except (OSError, ValueError):
        pass
    return DEFAULT_ORIGIN


def api_call(origin, path, payload=None, token="", get=False):
    """调用中央账号 API。自签证书场景跳过链校验（数据仍走 TLS 加密）。"""
    endpoint = urlsplit(origin)
    if endpoint.scheme != "https" or not endpoint.hostname:
        raise AccountError("中央账号地址无效。", 503)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    context = ssl._create_unverified_context()
    connection = http.client.HTTPSConnection(
        endpoint.hostname, endpoint.port or 443, timeout=20, context=context
    )
    try:
        method = "GET" if get else "POST"
        body = None if get else json.dumps(payload or {}).encode("utf-8")
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        raw = response.read(65536)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            raise AccountError("中央账号服务返回了无法识别的结果。", 502)
        if response.status != 200 or not isinstance(data, dict):
            detail = data.get("error", "") if isinstance(data, dict) else ""
            raise AccountError("中央账号服务拒绝了操作" + ("：" + detail if detail else "。"), response.status)
        if not data.get("ok"):
            raise AccountError(data.get("error") or "操作失败。", response.status)
        return data
    except (OSError, http.client.HTTPException) as error:
        raise AccountError("连不上中央账号服务，请检查网络。" + str(error)[:80], 502) from error
    finally:
        connection.close()


class LocalDevice:
    """本机设备身份：device_key 稳定保存，重启不变化。"""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "central-device.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            key = data.get("device_key", "")
            if DEVICE_KEY.fullmatch(key):
                return key, str(data.get("name") or "")[:48]
        except (OSError, ValueError):
            pass
        return "", ""

    def ensure(self):
        key, name = self.load()
        if not key:
            import secrets
            key = secrets.token_urlsafe(24)
            name = socket.gethostname()[:48] or "这台电脑"
            self.save(key, name)
        return key, name

    def save(self, key, name):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"device_key": key, "name": name}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def clear(self):
        try:
            self.path.unlink()
        except OSError:
            pass


class LocalSession:
    """记住登录：把会话 token 持久化，软件重启后自动恢复。"""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "central-session.json"

    def load(self, origin):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            token = data.get("token", "")
            username = data.get("username", "")
            saved_origin = data.get("origin", "")
            # 服务器地址变了就作废旧会话，避免拿着旧站的 token 请求新站
            if saved_origin and saved_origin != origin:
                self.clear()
                return "", ""
            if TOKEN.fullmatch(token) and isinstance(username, str) and USERNAME.fullmatch(username):
                return username, token
        except (OSError, ValueError):
            pass
        return "", ""

    def save(self, username, token, origin):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"username": username, "token": token, "origin": origin}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def clear(self):
        try:
            self.path.unlink()
        except OSError:
            pass


class CentralAccount:
    def __init__(self, state_dir, origin=None, public_origin=None):
        self.lock = threading.RLock()
        self.origin = origin or configured_origin()
        # 被分享方用来上报自己的公网地址; launcher 注入一个返回当前 ts.net 地址的回调
        self.public_origin = public_origin
        self.local = LocalDevice(state_dir)
        self.session = LocalSession(state_dir)
        self.clear()
        # 恢复上次登录的会话；失效时由 read() 的 401 分支自动清除
        username, token = self.session.load(self.origin)
        if username and token:
            self.username, self.token = username, token

    def clear(self, forget=False):
        self.username = self.token = ""
        self.devices = []
        self.shares = {"outgoing": [], "incoming": []}
        if forget:
            self.session.clear()

    def state(self, notice=""):
        local_key, _ = self.local.load()
        return {
            "username": self.username,
            "origin": self.origin,
            "devices": list(self.devices),
            "shares": self.shares,
            "localDeviceKey": local_key,
            "notice": notice,
        }

    def read(self):
        with self.lock:
            if not self.token:
                return self.state()
            self.heartbeat()
            try:
                data = api_call(self.origin, "/api/devices", token=self.token, get=True)
            except AccountError as error:
                if error.status == 401:
                    self.clear(forget=True)
                    return self.state(notice="账号登录已失效，请重新登录。")
                return self.state(notice="暂时无法获取设备列表。")
            self.devices = data.get("devices") or []
            try:
                shares = api_call(self.origin, "/api/shares", token=self.token, get=True)
                self.shares = {
                    "outgoing": shares.get("outgoing") or [],
                    "incoming": shares.get("incoming") or [],
                }
            except AccountError:
                self.shares = {"outgoing": [], "incoming": []}
            return self.state()

    def change(self, data):
        with self.lock:
            action = data.get("action")
            if action == "login":
                return self.login(data)
            if action == "register":
                return self.register(data)
            if action == "logout":
                return self.logout()
            if action == "refresh":
                return self.read()
            if action == "rename" and self.token:
                return self.rename(data)
            if action == "unbind" and self.token:
                return self.unbind(data)
            if action == "share_create" and self.token:
                return self.share_create(data)
            if action == "share_revoke" and self.token:
                return self.share_revoke(data)
            if action == "open" and self.token:
                return self.open_device(data.get("device"))
            raise AccountError("请先登录画布账号。", 401)

    def login(self, data):
        if self.token:
            raise AccountError("请先退出当前账号。", 409)
        username, password = data.get("username"), data.get("password")
        if not isinstance(username, str) or not USERNAME.fullmatch(username.strip()) or (
            not isinstance(password, str) or not 1 <= len(password) <= 128
        ):
            raise AccountError("请输入完整的画布账号和密码。", 401)
        try:
            result = api_call(self.origin, "/api/login", {"username": username.strip(), "password": password})
        except AccountError as error:
            if error.status == 401:
                raise AccountError("账号或密码不正确。", 401) from error
            raise
        token, authenticated = result.get("token"), result.get("username")
        if not isinstance(token, str) or not TOKEN.fullmatch(token) or not isinstance(authenticated, str):
            raise AccountError("中央账号服务返回的登录信息不完整。", 502)
        return self._adopt_session(authenticated, token, "已登录，本机已接入账号。")

    def register(self, data):
        if self.token:
            raise AccountError("请先退出当前账号。", 409)
        username, password = data.get("username"), data.get("password")
        invite = data.get("invite")
        if not isinstance(username, str) or not USERNAME.fullmatch(username.strip()) or (
            not isinstance(password, str) or not 12 <= len(password) <= 128
        ):
            raise AccountError("账号需 3 位以上英文数字，密码至少 12 位。", 401)
        if not isinstance(invite, str) or not invite.strip():
            raise AccountError("请填写邀请码。", 401)
        result = api_call(self.origin, "/api/register", {
            "username": username.strip(), "password": password, "invite": invite.strip().upper(),
        })
        token, authenticated = result.get("token"), result.get("username")
        if not isinstance(token, str) or not TOKEN.fullmatch(token) or not isinstance(authenticated, str):
            raise AccountError("中央账号服务返回的注册信息不完整。", 502)
        return self._adopt_session(authenticated, token, "账号已创建，本机已接入。")

    def _adopt_session(self, authenticated, token, success_notice):
        self.username, self.token = authenticated, token
        self.session.save(authenticated, token, self.origin)
        # 本机作为一台设备自动接入
        key, name = self.local.ensure()
        try:
            api_call(self.origin, "/api/devices/bind", {
                "device_key": key, "name": name, "origin": "",
            }, token=token)
        except AccountError:
            self.devices = []
            return self.state(notice="账号已登录，但本机设备绑定失败，请重试或联系管理员。")
        # 用 /api/devices 刷新, 补上 own/online/shares 字段供界面渲染
        state = self.read()
        state["notice"] = success_notice
        return state

    def rename(self, data):
        key, _ = self.local.load()
        name = str(data.get("name", "")).strip()
        if not key or not name:
            raise AccountError("请填写新的电脑名称。", 401)
        api_call(self.origin, "/api/devices/rename",
                 {"device_key": key, "name": name}, token=self.token)
        return self.read_with_notice("电脑名称已更新。")

    def unbind(self, data):
        key, _ = self.local.load()
        if not key:
            raise AccountError("本机尚未绑定设备。", 409)
        api_call(self.origin, "/api/devices/unbind", {"device_key": key}, token=self.token)
        # 解绑本机后清除设备身份, 下次登录重新生成
        self.local.clear()
        return self.read_with_notice("本机已解绑。")

    def share_create(self, data):
        device_id, username = data.get("device_id"), str(data.get("username", "")).strip()
        if not device_id or not username:
            raise AccountError("请选择设备并填写对方账号。", 401)
        api_call(self.origin, "/api/shares/create",
                 {"device_id": device_id, "username": username}, token=self.token)
        return self.read_with_notice("已分享给 " + username + "。")

    def share_revoke(self, data):
        share_id = data.get("share_id")
        if not share_id:
            raise AccountError("分享记录无效。", 401)
        api_call(self.origin, "/api/shares/revoke", {"share_id": share_id}, token=self.token)
        return self.read_with_notice("已撤销分享。")

    def read_with_notice(self, notice):
        state = self.read()
        state["notice"] = notice
        return state

    def open_device(self, device):
        # 兼容两种标识：前端下拉框传的是设备 id，历史调用也可能传 device_key
        needle = str(device)
        match = next(
            (d for d in self.devices
             if needle == str(d.get("id")) or needle == str(d.get("device_key"))),
            None,
        )
        if match is None:
            raise AccountError("请选择已绑定的设备。", 409)
        if not match.get("online"):
            raise AccountError("这台设备暂时离线。", 409)
        # 只有 device_key 与本机一致才是本机: 直接进本机画布, 关弹窗即可
        local_key, _ = self.local.load()
        if local_key and str(match.get("device_key", "")) == local_key:
            return {"local": True, "username": self.username}
        # 自己的另一台电脑 / 别人分享的设备: 向中央申请一次性进门票据 + 对方公网地址
        try:
            issued = api_call(self.origin, "/api/tickets/issue",
                              {"device_id": match.get("id")}, token=self.token)
        except AccountError as error:
            if error.status in (401, 403):
                raise AccountError("这台设备无法进入，请刷新列表或联系分享者。", error.status) from error
            raise AccountError("无法获取进门凭证，请稍后重试。", 502) from error
        device_origin = str(issued.get("origin", "")).rstrip("/")
        if not device_origin:
            raise AccountError("分享方电脑未开启公网共享，请对方开启后重试。", 409)
        # portal 也用设备地址: 既是 ts.net 域名(过 C# 白名单), 也被对方本机用来核验票据来源
        return {
            "local": False,
            "deviceOrigin": device_origin + "/",
            "accountOrigin": device_origin + "/",
            "ticket": issued.get("ticket", ""),
        }

    def logout(self):
        token = self.token
        self.clear(forget=True)
        if token:
            try:
                api_call(self.origin, "/api/logout", {"token": token}, token=token)
            except AccountError:
                return self.state(notice="已在本机退出，云端会话可能仍未确认。")
        return self.state(notice="已退出账号。")

    def heartbeat(self):
        if not self.token:
            return
        key, _ = self.local.load()
        if key:
            payload = {"device_key": key}
            if self.public_origin:
                try:
                    value = self.public_origin()
                    if isinstance(value, str) and value.startswith("https://"):
                        payload["origin"] = value.strip().rstrip("/")
                except Exception:
                    # 没有 Tailscale / 未开启公网共享时只影响远程进门, 不影响设备列表
                    pass
            try:
                api_call(self.origin, "/api/devices/heartbeat", payload, token=self.token)
            except AccountError:
                pass
