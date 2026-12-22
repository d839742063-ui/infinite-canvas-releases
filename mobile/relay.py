"""Account-bound Canvas connection. Outbound TLS only."""
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from pathlib import Path
from .server import MobileHandler, atomic_write, json_bytes
from .pool import Pool, remote
from urllib.parse import urlencode

EDGE = "124.221.78.91"
PORT = 8443
HOST = f"{EDGE}:{PORT}"
URL = "https://" + HOST
PIN = "ea708d5ea9bb245991cd0c65192916069f752e76c2b33b5b5acadc5b87e19971"
CA = Path(__file__).with_name("relay-ca.crt")
ALPN = "canvas-pc-v2"


def tls_context(device=False):
    ctx = ssl.create_default_context(cafile=str(CA))
    ctx.set_alpn_protocols([ALPN] if device else ["http/1.1"])
    return ctx


def verify(conn):
    if hashlib.sha256(conn.getpeercert(binary_form=True)).hexdigest() != PIN:
        raise ValueError("中转证书已变更，请确认电脑端版本。")


def control(action, fields):
    c = http.client.HTTPSConnection(EDGE, PORT, timeout=12, context=tls_context())
    try:
        c.connect()
        verify(c.sock)
        c.request("POST", "/" + action, json_bytes(fields), {
            "Host": HOST, "Origin": URL, "Content-Type": "application/json", "Connection": "close"})
        r = c.getresponse()
        try:
            data = json.loads(r.read(4096))
        except ValueError:
            raise ValueError(f"国内中转暂不可用（HTTP {r.status}）") from None
        if r.status != 200:
            raise ValueError(data.get("error") or "无法连接账号入口")
        return data
    finally:
        c.close()


def portal(path, cookie='', form=None, caller=''):
    """Single pinned request, no redirects, no system proxy or browser cookie jar."""
    c=http.client.HTTPSConnection(EDGE,PORT,timeout=9,context=tls_context())
    try:
        c.connect()
        verify(c.sock)
        headers={'Host':HOST,'Origin':URL,'Connection':'close'}
        if cookie:
            headers['Cookie']=cookie
        if caller:
            headers['X-Canvas-Enroll']=caller
        if form is not None:
            headers['Content-Type']='application/x-www-form-urlencoded'
        c.request('GET' if form is None else 'POST',path,
                  None if form is None else urlencode(form).encode(),headers)
        res=c.getresponse()
        body=res.read(65536)
        if path=='/login':
            found=re.match(r'__Host-canvasHub=[0-9a-f]{64}(?=;)',res.getheader('Set-Cookie',''))
            if res.status!=303 or not found:
                raise ValueError('设备同步登录失败，请检查密码或稍后重试')
            return found[0]
        if res.status not in (200,303):
            raise ValueError('设备暂不可用')
        return body
    finally:
        c.close()


class Relay:
    def __init__(self, sharing):
        self.sharing = sharing
        self.file = sharing.data_dir / "relay-device-v2.json"
        self.guard = threading.RLock()
        self.sockets = set()
        self.online = 0
        self.error = ""
        self.stop = threading.Event()
        self.stop.set()
        self.state = {}
        if self.file.exists():
            try:
                s = json.loads(self.file.read_text(encoding="utf-8"))
                if (isinstance(s,dict) and re.fullmatch("[0-9a-f]{24}",str(s.get("id",""))) and
                        re.fullmatch("[0-9a-f]{64}",str(s.get("token","")))):
                    self.state = s
            except (OSError,ValueError):
                pass

        self.pool=Pool(self)
        self.sync_stop=threading.Event()
        self.sync_note=""

    def sync(self,password):
        if not self.pool.auto():
            return
        self.sync_stop.set()
        self.sync_stop=threading.Event()
        self.sync_note="正在同步同账号电脑"
        threading.Thread(target=self.discover,args=(self.state.copy(),[password],self.sync_stop),daemon=True).start()

    def discover(self,state,credentials,stop):
        # Only keep the temporary hub session in RAM. Paired IDs survive restarts.
        password=credentials.pop()
        cookie=''
        try:
            for attempt in range(3):
                if stop.is_set() or not self.pool.auto():
                    return
                try:
                    cookie=portal('/login',form=dict(user=state['user'],password=password))
                    break
                except (OSError,http.client.HTTPException):
                    if attempt==2 or stop.wait(4):
                        raise
            password=None
            deadline=time.monotonic()+43140
            first=True
            while not stop.is_set() and time.monotonic()<deadline:
                if not self.pool.auto() or self.state.get('id')!=state['id']:
                    return
                if not self.online:
                    stop.wait(.5)
                    continue
                try:
                    page=portal('/',cookie)
                    devices=re.findall(rb'href="/d/([0-9a-f]{24})/"',page)
                    if state['id'].encode() not in devices:
                        raise ValueError('未找到本机')
                    missing=False
                    for raw in devices:
                        peer=raw.decode()
                        if peer==state['id'] or (not first and peer in self.pool.known()):
                            continue
                        if stop.is_set() or not self.pool.auto():
                            return
                        try:
                            info=json.loads(portal('/d/'+peer+'/_shared/pool-enroll',cookie,caller=state['id']))
                            if info.get('device')!=peer or not re.fullmatch('[0-9a-f]{64}',info['nonce']):
                                raise ValueError('设备验证失败')
                            if stop.is_set() or not self.pool.auto():
                                return
                            ack=remote(state,peer,dict(op='enroll',nonce=info['nonce'],name=state['name']))
                            if ack.get('device')!=peer:
                                raise ValueError('设备确认失败')
                            self.pool.remember(state['id'],peer,info['name'])
                        except (OSError,http.client.HTTPException,ValueError,KeyError,TypeError):
                            missing=True
                    first=False
                    note='部分电脑待同步，请确认两端已更新并开启自动接单' if missing else ''
                except (OSError,http.client.HTTPException,ValueError):
                    note='设备同步重试中'
                if not stop.is_set():
                    self.sync_note=note
                stop.wait(15 if note else 60)
        except (ValueError,OSError,http.client.HTTPException):
            if not stop.is_set():
                self.sync_note='同步失败，请核对密码后重新同步'
        finally:
            if cookie:
                try:
                    portal('/logout',cookie,form={})
                except (OSError,http.client.HTTPException,ValueError):
                    pass

    def bootstrap(self):
        try:
            token = (self.sharing.data_dir.parent/"InfiniteCanvas"/"Relay"/"pair.bin").read_bytes()
            if len(token)==32:
                return token.hex()
        except OSError:
            pass
        return ""

    def status(self):
        with self.guard:
            return {**{k:self.state.get(k,"") for k in ("user","name","id")},
                    "enabled":self.state.get("enabled") is True,"online":self.online>0,
                    "url":URL+"/","error":self.error,"computer":socket.gethostname()[:40],
                    "first":bool(self.bootstrap()),"autoPool":self.pool.auto(),
                    "autoPreference":self.pool.cfg.get("automatic",True),
                    "poolPeers":len(self.pool.known()),"poolSync":self.sync_note}

    def save(self,state):
        atomic_write(self.file,json_bytes(state))
        self.state=state

    def change(self, data):
        action = data.get("action")
        if action=="relay-status":
            return self.status()
        with self.sharing.lock:
            if action in ("relay-bind","relay-register"):
                if self.state:
                    raise ValueError("请先退出当前账号")
                fields = {k:str(data.get(k,"")) for k in ("name","user","password","invite")}
                fields["name"]=fields["name"].strip()
                if not re.fullmatch(r"[\w.-]{3,32}",fields["user"].strip()) or not 10<=len(fields["password"])<=128:
                    raise ValueError("账号需 3–32 个字符，密码需 10–128 个字符")
                if not 1<=len(fields["name"])<=40:
                    raise ValueError("请填写电脑名称")
                if action=="relay-register" and not fields["invite"]:
                    fields["bootstrap"]=self.bootstrap()
                fields["token"]=secrets.token_hex(32)
                result=control("register" if action=="relay-register" else "bind",fields)
                self.save(dict(user=result["user"],id=result["id"],name=result["name"],
                               token=fields["token"],enabled=True))
                self.start()
                self.sync(fields["password"])
            elif action=="relay-pool-sync":
                if not self.pool.auto() or not isinstance(data.get("password"),str) or not 10<=len(data["password"])<=128:
                    raise ValueError("请开启国内共享和自动接单，并输入画布密码")
                self.sync(data["password"])
            elif action=="relay-logout" and self.state:
                self.close()
                self.save({**self.state,"enabled":False})
                try:
                    control("unbind",{"token":self.state["token"]})
                except (OSError, http.client.HTTPException, ValueError):
                    raise ValueError("已停止共享，服务器离线，恢复网络后请再次点退出并解绑") from None
                self.save({})
                self.pool.forget_account()
                self.error=""
            elif action=="relay-toggle" and self.state and type(data.get("enabled")) is bool:
                self.save({**self.state,"enabled":data["enabled"]})
                if data["enabled"]:
                    self.start()
                else:
                    self.close()
            else:
                raise ValueError("请先登录国内共享账号")
        return self.status()

    def start(self):
        with self.sharing.lock:
            if not self.state.get("enabled") or not self.stop.is_set():
                return
            if not self.sharing.server:
                self.sharing.ensure_local()
            if not self.sharing.server:
                raise ValueError("请先关闭独立移动预览，再开启国内共享")
            ctx=tls_context(True)
            self.stop=threading.Event()
            self.error=""
            for i in range(8):
                args=(ctx,self.stop,self.sharing.server,self.state.copy(),i*.35)
                threading.Thread(target=self.worker,args=args,daemon=True).start()

    def close(self):
        with self.guard:
            self.stop.set()
            self.sync_stop.set()
            self.sync_note=""
            with self.pool.lock:
                self.pool.pending.clear()
            self.online=0
            self.error=""
            for conn in tuple(self.sockets):
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
            self.sockets.clear()

    def worker(self,ctx,stop,server,state,delay):
        prefix="/d/"+state["id"]
        class DeviceRequest(MobileHandler):
            relay_prefix=prefix
            relay_host=HOST
            def do_GET(handler):
                if handler.route!="/_shared/pool-enroll":
                    return super().do_GET()
                try:
                    if stop.is_set():
                        raise ValueError()
                    info=self.pool.challenge(state["id"],handler.headers.get("X-Canvas-Enroll",""))
                except ValueError:
                    return handler.reply(403)
                handler.reply(200,json_bytes(info))
        retry=1
        while not stop.wait(delay):
            conn=None
            active=False
            try:
                raw=socket.create_connection((EDGE,PORT),timeout=10)
                conn=ctx.wrap_socket(raw,server_hostname=EDGE)
                verify(conn)
                if conn.selected_alpn_protocol()!=ALPN:
                    raise ValueError("服务版本不匹配")
                with self.guard:
                    if stop.is_set():
                        return
                    self.sockets.add(conn)
                conn.sendall(state["token"].encode())
                if conn.recv(1)!=b"R":
                    raise ValueError("设备绑定已失效，请退出后重新登录")
                ident=b""
                while len(ident)<24:
                    chunk=conn.recv(24-len(ident))
                    if not chunk:
                        raise EOFError()
                    ident+=chunk
                if ident.decode()!=state["id"]:
                    raise ValueError("设备与账号不匹配")
                with self.guard:
                    if stop.is_set():
                        return
                    self.online+=1
                    self.error=""
                    active=True
                delay=0.08
                retry=1
                conn.settimeout(50)
                marker=conn.recv(1)
                if marker==b"P" and not stop.is_set():
                    self.pool.incoming(conn,state["id"])
                elif marker==b"H" and not stop.is_set():
                    conn.settimeout(180)
                    DeviceRequest(conn,("127.0.0.1",0),server)
                    # Send TLS close_notify before dropping the socket, especially
                    # when the hub is still draining a large response to a phone.
                    conn.settimeout(2)
                    try:
                        conn.unwrap().close()
                    except (OSError,ValueError):
                        pass
            except Exception as exc:
                delay=retry
                retry=min(25,retry*2)
                with self.guard:
                    if not stop.is_set() and not active:
                        self.error=str(exc) if isinstance(exc,ValueError) else "正在重新连接国内中转"
            finally:
                with self.guard:
                    if active and not stop.is_set():
                        self.online-=1
                    self.sockets.discard(conn)
                if conn:
                    conn.close()

