"""Manage the Windows desktop application's Tailscale sharing entries."""

import ctypes
from ctypes import wintypes
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import threading
import urllib.parse

from .account_directory import AccountDirectory, DirectoryEnrollment, directory_origin
from .accounts import AccountError, CanvasAccounts
from .server import COMFY_PREFIX, FUNNEL_PREFIX, MobileServer, PublicAccess, atomic_write, json_bytes


SHARED_PORT = 8125
SHARED_ORIGIN = f"http://127.0.0.1:{SHARED_PORT}"
FUNNEL_ORIGIN = SHARED_ORIGIN + FUNNEL_PREFIX
FUNNEL_PORTS = (443, 8443, 10000)
DEFAULT_HTTPS_PORT = 9443
DNS_NAME = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net")
ACCESS_DENIED = re.compile(r"access (?:is )?denied|not allowed|permission denied|administrator|access required|拒绝访问", re.I)


class SharingError(RuntimeError):
    pass


class ShellExecution(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


def elevate_tailscale(executable, args):
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    call = shell.ShellExecuteExW
    call.argtypes = (ctypes.POINTER(ShellExecution),)
    call.restype = wintypes.BOOL
    execute = ShellExecution()
    execute.cbSize = ctypes.sizeof(execute)
    execute.fMask = 0x40 | 0x100
    execute.lpVerb = "runas"
    execute.lpFile = str(executable)
    execute.lpParameters = subprocess.list2cmdline(args)
    execute.nShow = 0
    if not call(ctypes.byref(execute)):
        if ctypes.get_last_error() == 1223:
            raise SharingError("管理员授权已取消。")
        raise SharingError("无法以管理员权限配置 Tailscale。")
    try:
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        if kernel.WaitForSingleObject(execute.hProcess, 45000) != 0:
            raise SharingError("Tailscale 切换尚未完成，请重新打开共享设置查看状态。")
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(execute.hProcess, ctypes.byref(exit_code)) or exit_code.value != 0:
            raise SharingError("Tailscale 未应用共享设置。请确认电脑已连接 Tailscale，并已启用 HTTPS。")
    finally:
        kernel.CloseHandle(execute.hProcess)


class DesktopSharing:
    def __init__(self, data_dir, executable=None):
        self.data_dir = data_dir
        self.state_file = data_dir / "desktop-sharing.json"
        self.executable = executable or Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        self.lock = threading.RLock()
        self.server = None
        self.worker = None
        self.accounts = CanvasAccounts(data_dir)
        self.directory = DirectoryEnrollment(self.accounts, directory_origin())
        self.account_pulse = threading.Event()
        self.account_stopping = threading.Event()
        self.account_worker = None

    def saved_state(self):
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def persist(self, enabled, port=0, owner=""):
        state = {**self.saved_state(), "enabled": enabled, "port": port, "owner": owner}
        self.write_state(state)

    def write_state(self, state):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(self.state_file, json_bytes(state))

    def cli(self, args, write=False):
        if not self.executable.is_file():
            raise SharingError("这台电脑还没安装 Tailscale。安装并登录后再开启共享。")
        try:
            result = subprocess.run([str(self.executable), *args], stdin=subprocess.DEVNULL,
                                    capture_output=True, encoding="utf-8", errors="replace",
                                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SharingError("未能读取 Tailscale，请确认它正在运行。") from error
        if result.returncode == 0:
            return result.stdout
        detail = (result.stderr + "\n" + result.stdout).strip()
        if args[0] == "funnel" and ("login.tailscale.com" in detail or "nodeattr" in detail.lower()):
            raise SharingError("请在 Tailscale 管理后台的 Access controls 中授权这台电脑使用 Funnel。")
        if write and ACCESS_DENIED.search(detail) and not ctypes.windll.shell32.IsUserAnAdmin():
            elevate_tailscale(self.executable, args)
            return ""
        if "https" in detail.lower() or "serve is not enabled" in detail.lower():
            raise SharingError("Tailscale 还没启用 HTTPS 或 Serve，请在 Tailscale 管理后台启用后重试。")
        raise SharingError("Tailscale 未应用设置，请确认它已连接并有权限管理 Serve。")

    def identity(self):
        data = json.loads(self.cli(["status", "--json"]) or "{}")
        info = data.get("Self") or {}
        dns = (info.get("DNSName") or "").lower().rstrip(".")
        owner = (data.get("User") or {}).get(str(info.get("UserID")), {}).get("LoginName", "")
        if data.get("BackendState") != "Running" or not DNS_NAME.fullmatch(dns) or not owner:
            raise SharingError("请在这台电脑登录并连接 Tailscale，再开启共享。")
        return dns, owner.lower()

    def config(self):
        return json.loads(self.cli(["serve", "status", "--json"]) or "{}") or {}

    @staticmethod
    def routes(config, dns, target=None):
        if target is None:
            target = SHARED_ORIGIN
        tcp = config.get("TCP") or {}
        funnel = config.get("AllowFunnel") or {}
        found = {}
        for host, entry in (config.get("Web") or {}).items():
            if not host.startswith(dns + ":") or (target == SHARED_ORIGIN and funnel.get(host)):
                continue
            port = host[len(dns) + 1:]
            if not port.isdigit() or not (tcp.get(port) or {}).get("HTTPS"):
                continue
            root = (entry.get("Handlers") or {}).get("/") or {}
            if root.get("Proxy", "").rstrip("/") == target:
                found[int(port)] = host
        return found

    def local_status(self):
        connection = http.client.HTTPConnection("127.0.0.1", SHARED_PORT, timeout=0.7)
        try:
            connection.request("GET", "/_shared/status")
            response = connection.getresponse()
            data = json.loads(response.read(4096))
            if response.status == 200 and data.get("application") == "infinite-canvas-mobile-v1":
                return data
        except (OSError, http.client.HTTPException, ValueError, AttributeError):
            pass
        finally:
            connection.close()
        return None

    def ensure_local(self, host, owner):
        if self.server:
            self.server.set_remote_access(host, owner)
            return
        existing = self.local_status()
        if existing:
            # A service started by the prior preview can already own the exact same endpoint.
            if existing.get("publicHost") not in (None, host):
                raise SharingError("本机已有另一个共享服务在运行，请先关闭它。")
            return
        try:
            server = MobileServer(SHARED_PORT, self.data_dir, "http://127.0.0.1:8188")
        except OSError as error:
            raise SharingError("无法启动共享服务，请检查本机端口 8125 是否被占用。") from error
        except ValueError as error:
            raise SharingError("无法读取共享项目数据。") from error
        server.accounts = self.accounts
        server.directory_enrollment = self.directory
        server.account_directory = AccountDirectory(self.data_dir)
        server.shared_comfy_base = self.saved_state().get("sharedComfyBase") or server.comfy_base
        server.set_remote_access(host, owner)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.15}, daemon=True)
        worker.start()
        self.server = server
        self.worker = worker

    def restore(self):
        try:
            with self.lock:
                saved = self.saved_state()
                if saved.get("enabled"):
                    self.status(restore=True)
                else:
                    self.ensure_local("", "")
                if saved.get("directoryOnline") and self.directory.directory_base:
                    dns, _ = self.identity()
                    port = saved.get("publicPort")
                    authority = dns if port == 443 else f"{dns}:{port}"
                    if self.directory.directory_base == f"https://{authority}":
                        self.set_public_enabled(True)
                else:
                    try:
                        self.remove_public_routes(write=False)
                    except (SharingError, ValueError):
                        pass
        except (SharingError, OSError, ValueError):
            pass
        with self.lock:
            if not self.account_worker or not self.account_worker.is_alive():
                self.account_stopping.clear()
                self.account_worker = threading.Thread(target=self.account_heartbeat, daemon=True)
                self.account_worker.start()

    def account_heartbeat(self):
        while not self.account_stopping.is_set():
            self.account_pulse.wait(25)
            self.account_pulse.clear()
            if self.account_stopping.is_set():
                break
            try:
                if self.accounts.heartbeat() and self.server:
                    self.server.reset_public_session()
                self.directory.publish()
            except (OSError, sqlite3.Error):
                continue

    def account_status(self):
        try:
            status = self.accounts.status()
            if status.get("role") == "host" and status.get("url") and self.directory.directory_base:
                status["directoryStatus"] = self.directory.message or "正在登记到统一账号入口"
            return status
        except (OSError, sqlite3.Error):
            return {"error": "暂时无法读取画布账号数据。"}

    def change_account(self, data):
        with self.lock:
            action = data.get("action")
            try:
                if action == "create-account":
                    self.accounts.create(data)
                    self.account_pulse.set()
                elif action == "bind-device":
                    self.accounts.link(data)
                    self.account_pulse.set()
                elif action == "unbind-device":
                    self.accounts.unbind()
                    if self.server:
                        self.server.reset_public_session()
                elif action == "reset-account":
                    self.accounts.reset_owner()
                    if self.server:
                        self.server.reset_public_session()
                elif action == "set-device-comfy":
                    return self.set_device_comfy(data.get("baseUrl"))
                else:
                    raise AccountError("无法识别账号操作。")
            except (OSError, sqlite3.Error) as error:
                raise AccountError("暂时无法保存画布账号数据。", 503) from error
            return self.status()

    def set_device_comfy(self, value):
        base = value.strip().rstrip("/") if isinstance(value, str) else ""
        try:
            parsed = urllib.parse.urlsplit(base)
            if (len(base) > 1024 or parsed.scheme not in ("http", "https") or not parsed.hostname or
                    parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or
                    parsed.port == 0 or not COMFY_PREFIX.fullmatch(parsed.path) or
                    any(segment in (".", "..") for segment in parsed.path.split("/"))):
                raise ValueError("invalid ComfyUI address")
        except ValueError as error:
            raise AccountError("共享设备需要有效的 ComfyUI 服务地址。") from error
        state = self.saved_state()
        if state.get("sharedComfyBase") != base:
            self.write_state({**state, "sharedComfyBase": base})
        if self.server:
            self.server.shared_comfy_base = base
        return {"ok": True}

    def status(self, restore=True):
        with self.lock:
            current = self.saved_state()
            try:
                dns, owner = self.identity()
                config = self.config()
                ports = self.routes(config, dns)
                port = current.get("port")
                if port not in ports:
                    port = min(ports, default=0)
                host = ports.get(port)
                owner_changed = bool(current.get("owner") and current["owner"] != owner)
                if self.server and owner_changed:
                    self.server.set_remote_access()
                local = self.local_status()
                if host and restore and current.get("enabled") and current.get("owner") == owner:
                    if not local or (self.server and local.get("publicHost") != host):
                        self.ensure_local(host, owner)
                        local = self.local_status()
                ready = bool(not owner_changed and local and host and local.get("publicHost", host) == host)
                public = self.public_status(config, dns)
                return {"available": True, "enabled": bool(host), "localReady": bool(local),
                        "url": f"https://{host}/" if ready else "",
                        "public": public,
                        "account": self.account_status(),
                        "message": "Tailscale 账号已变更，请重新开启私网共享。" if owner_changed else
                                   "共享已开启" if ready else
                                   ("共享服务还未启动，请关闭再重新开启。" if host else "共享已关闭")}
            except (SharingError, ValueError) as error:
                if self.server:
                    self.server.set_remote_access()
                public_enabled = bool(self.server and self.server.public_access)
                return {"available": False, "enabled": False, "localReady": bool(self.local_status()),
                        "public": {"enabled": public_enabled, "message": "暂时无法读取 Tailscale 状态。"},
                        "account": self.account_status(),
                        "url": "", "message": str(error) if isinstance(error, SharingError) else "未能读取 Tailscale 状态。"}

    def public_status(self, config, dns):
        access = self.server.public_access if self.server else None
        if access:
            public_hosts = config.get("AllowFunnel") or {}
            if any(public_hosts.get(host) and (dns if port == 443 else host) == access.host
                   for port, host in self.routes(config, dns, FUNNEL_ORIGIN).items()):
                return {"enabled": True, "url": f"https://{access.host}/", "code": access.code,
                        "message": "公网共享已开启"}
            self.server.set_public_access()
            self.account_pulse.set()
        return {"enabled": False, "message": "公网共享已关闭"}

    def remove_public_routes(self, write):
        dns, _ = self.identity()
        config = self.config()
        public_hosts = config.get("AllowFunnel") or {}
        routes = self.routes(config, dns, FUNNEL_ORIGIN)
        for port, host in routes.items():
            command = "funnel" if public_hosts.get(host) else "serve"
            self.cli([command, f"--https={port}", "--set-path=/", "off"], write=write)
        if routes and self.routes(self.config(), dns, FUNNEL_ORIGIN):
            raise SharingError("画布访问已关闭，Tailscale 入口仍待移除。")

    def set_public_enabled(self, enabled):
        with self.lock:
            if not enabled:
                state = self.saved_state()
                if state.get("directoryOnline"):
                    self.write_state({**state, "directoryOnline": False})
                if self.server:
                    self.server.set_public_access()
                    self.account_pulse.set()
                self.remove_public_routes(write=True)
                return self.status()

            dns, _ = self.identity()
            if not self.server:
                self.ensure_local("", "")
            if not self.server:
                raise SharingError("请先关闭独立运行的移动预览服务，再在桌面版开启公网共享。")
            config = self.config()
            current = self.public_status(config, dns)
            if current["enabled"]:
                return self.status()
            managed = self.routes(config, dns, FUNNEL_ORIGIN)
            occupied = set((config.get("TCP") or {}).keys())
            for foreground in (config.get("Foreground") or {}).values():
                occupied.update((foreground.get("TCP") or {}).keys())
            saved = self.saved_state()
            preferred = saved.get("publicPort")
            choices = FUNNEL_PORTS
            if preferred in FUNNEL_PORTS:
                if self.account_status().get("role") == "host":
                    choices = (preferred,)
                else:
                    choices = (preferred, *FUNNEL_PORTS)
            port = next((port for port in choices if port in managed or str(port) not in occupied), 0)
            if not port:
                if len(choices) == 1:
                    raise SharingError(f"账号入口使用的 {preferred} 端口已被其他 Tailscale 服务占用。")
                raise SharingError("Tailscale 的 443、8443 和 10000 端口都在使用中，请先释放其中一个。")
            self.cli(["funnel", "--bg", f"--https={port}", FUNNEL_ORIGIN], write=True)
            config = self.config()
            host = self.routes(config, dns, FUNNEL_ORIGIN).get(port)
            if not host or not (config.get("AllowFunnel") or {}).get(host):
                raise SharingError("Funnel 公网入口尚未建立，请确认这台电脑已获授权，并已启用 HTTPS。")
            authority = dns if port == 443 else host
            directory_online = self.directory.directory_base == f"https://{authority}"
            if preferred != port or bool(saved.get("directoryOnline")) != directory_online:
                self.write_state({**saved, "publicPort": port, "directoryOnline": directory_online})
            # 访问码持久化: 自定义过就用保存的码, 否则首次生成后固定保存, 关闭/重启都不再变
            code_state = self.saved_state()
            code = code_state.get("publicCode") or secrets.token_hex(12)
            if code_state.get("publicCode") != code:
                self.write_state({**code_state, "publicCode": code})
            self.server.set_public_access(PublicAccess(authority, code, secrets.token_urlsafe(32)))
            self.account_pulse.set()
            return self.status()

    def set_enabled(self, enabled):
        with self.lock:
            current = self.saved_state()
            try:
                dns, owner = self.identity()
            except SharingError:
                if not enabled and self.server:
                    self.server.set_remote_access()
                    self.persist(False, current.get("port", 0), current.get("owner", ""))
                raise
            config = self.config()
            ports = self.routes(config, dns)
            if enabled:
                if ports:
                    port = current.get("port")
                    if port not in ports:
                        port = min(ports)
                    host = ports[port]
                    self.ensure_local(host, owner)
                else:
                    preferred = current.get("port", DEFAULT_HTTPS_PORT)
                    choices = [preferred, *range(DEFAULT_HTTPS_PORT, DEFAULT_HTTPS_PORT + 11)]
                    occupied = config.get("TCP") or {}
                    port = next((p for p in choices if type(p) is int and 1024 <= p <= 65535 and str(p) not in occupied), 0)
                    if not port:
                        raise SharingError("默认共享端口均已占用，请先释放一个 9443 到 9453 的端口。")
                    host = f"{dns}:{port}"
                    self.ensure_local(host, owner)
                    try:
                        self.cli(["serve", "--bg", f"--https={port}", SHARED_ORIGIN], write=True)
                        if self.routes(self.config(), dns).get(port) != host:
                            raise SharingError("Tailscale 没有建立私网入口，请确认 Serve 和 HTTPS 已启用。")
                    except Exception:
                        if self.server:
                            self.server.set_remote_access()
                        raise
                self.persist(True, port, owner)
            else:
                if self.server:
                    self.server.set_remote_access()
                self.persist(False, current.get("port") or min(ports, default=DEFAULT_HTTPS_PORT), owner)
                for port in ports:
                    self.cli(["serve", f"--https={port}", "--set-path=/", "off"], write=True)
                if self.routes(self.config(), dns):
                    raise SharingError("Tailscale 仍有共享入口，关闭未完成。请重试。")
            return self.status(restore=False)

    def set_public_code(self, code):
        """自定义访问码: 校验格式, 持久化, 若共享已开启则立即生效(会话失效)。"""
        with self.lock:
            code = code.strip() if isinstance(code, str) else ""
            if not self.valid_public_code(code):
                raise SharingError("访问码需为 6–32 位字母、数字或 - _ 字符。")
            state = self.saved_state()
            self.write_state({**state, "publicCode": code})
            self.apply_public_code(code)
            return self.status(restore=False)

    def reset_public_code(self):
        """重置为随机访问码(安全兜底)。"""
        with self.lock:
            code = secrets.token_hex(12)
            state = self.saved_state()
            self.write_state({**state, "publicCode": code})
            self.apply_public_code(code)
            return self.status(restore=False)

    @staticmethod
    def valid_public_code(code):
        return isinstance(code, str) and 6 <= len(code) <= 32 and bool(re.fullmatch(r"[A-Za-z0-9_-]+", code))

    def apply_public_code(self, code):
        """把新码应用到当前运行中的共享(若开启), 触发会话清空与断连使其立即生效。"""
        if not self.server:
            return
        access = self.server.public_access
        if access:
            updated = PublicAccess(access.host, code, secrets.token_urlsafe(32))
            self.server.set_public_access(updated)

    def close(self):
        with self.lock:
            self.account_stopping.set()
            self.account_pulse.set()
            if self.server:
                self.server.set_remote_access()
                public_was_enabled = bool(self.server.public_access)
                self.server.set_public_access()
                if public_was_enabled:
                    try:
                        self.remove_public_routes(write=False)
                    except (SharingError, ValueError):
                        pass
                self.server.shutdown()
                self.worker.join(timeout=2)
                self.server.server_close()
                self.server = None
