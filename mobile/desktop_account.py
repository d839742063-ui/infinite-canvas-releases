"""Account login for the local Windows sharing dialog."""

import threading

from .account_directory import directory_origin
from .accounts import TOKEN, USERNAME, AccountError, device_call, origin_for


class DesktopAccount:
    def __init__(self, directory_base=None):
        self.lock = threading.RLock()
        self.directory_base = directory_origin() if directory_base is None else directory_base
        self.clear()

    def clear(self):
        self.origin = self.username = self.token = ""

    def state(self, devices=(), notice=""):
        return {"username": self.username, "origin": self.origin, "devices": list(devices), "notice": notice}

    def read(self):
        with self.lock:
            if not self.token:
                return self.state()
            try:
                data = device_call(self.origin, "/account/client/devices", {}, self.token)
            except AccountError as error:
                if error.status == 401:
                    self.clear()
                    return self.state(notice="远端账号登录已失效，请重新登录。")
                return self.state(notice="暂时无法获取设备列表。")
            return self.state(data.get("devices") or ())

    def change(self, data):
        with self.lock:
            action = data.get("action")
            if action == "login":
                return self.login(data)
            if action == "logout":
                return self.logout()
            if action == "open" and self.token:
                return self.open_device(data.get("device"))
            raise AccountError("请登录远端画布账号。", 401)

    def login(self, data):
        if self.token:
            raise AccountError("请先退出当前远端账号。", 409)
        username, password = data.get("username"), data.get("password")
        if not isinstance(username, str) or not USERNAME.fullmatch(username.strip()) or (
            not isinstance(password, str) or not 1 <= len(password) <= 128
        ):
            raise AccountError("请输入完整的画布账号和密码。", 401)
        if not self.directory_base:
            raise AccountError("当前安装包尚未配置统一账号入口。", 503)
        try:
            resolved = device_call(self.directory_base, "/account/directory/find", {"username": username.strip()})
        except AccountError as error:
            if error.status == 404:
                raise AccountError("没找到该账号。请确认账号所在的电脑已升级并开启公网共享。", 404) from error
            raise AccountError("统一账号入口暂时不可用：" + str(error), error.status) from error
        origin = origin_for(resolved.get("origin"))
        try:
            remote = device_call(origin, "/account/client/login", {"username": username.strip(), "password": password})
        except AccountError as error:
            if error.status == 401:
                raise AccountError("账号或密码不正确。", 401) from error
            if error.status == 404:
                raise AccountError("该账号所在的电脑暂时无法登录。", 404) from error
            raise
        token, authenticated = remote.get("token"), remote.get("username")
        if (not isinstance(token, str) or not TOKEN.fullmatch(token) or
                not isinstance(authenticated, str) or not USERNAME.fullmatch(authenticated)):
            raise AccountError("远端账号入口返回的登录信息不完整。", 502)
        self.origin, self.username, self.token = origin, authenticated, token
        return self.state(remote.get("devices") or ())

    def open_device(self, device):
        try:
            selection = device_call(self.origin, "/account/client/select", {"device": device}, self.token)
        except AccountError as error:
            if error.status == 401:
                self.clear()
                raise AccountError("远端账号登录已失效，请重新登录。", 401) from error
            if error.status == 409:
                raise AccountError("这台设备暂时无法使用。请确认它已开启公网共享。", 409) from error
            raise
        ticket = selection.get("ticket")
        if not isinstance(ticket, str) or not TOKEN.fullmatch(ticket):
            raise AccountError("远端账号入口没有返回有效的设备登录凭证。", 502)
        return {"deviceOrigin": origin_for(selection.get("origin")), "accountOrigin": self.origin, "ticket": ticket}

    def logout(self):
        origin, token = self.origin, self.token
        self.clear()
        if token:
            try:
                device_call(origin, "/account/client/logout", {}, token)
            except AccountError:
                return self.state(notice="已在本机退出，远端账号入口暂时未确认退出。")
        return self.state(notice="已退出远端账号。")
