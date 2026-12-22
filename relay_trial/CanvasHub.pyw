"""Private Canvas multi-device gateway. Python 3.11+. Only account/device metadata persists."""
import sys
sys.dont_write_bytecode = True
import asyncio as a
import hashlib
import hmac
import html
import json
import re
import secrets
import sqlite3
import ssl
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import parse_qs

CERT = Path(r"C:\CanvasCentral\data\cert")
HOST = "124.221.78.91:8443"
ALPN = "canvas-pc-v2"
RATE = 320 * 1024
COOKIE = "__Host-canvasHub"
# Only the existing administrator computer can redeem this once to bootstrap.
BOOT = "3f85c6b7ddb0f36998ba62adb39c5dea6639b492bd3677d9c655ca07b5463157"


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000)


def page(body):
    return ("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>\u65e0\u9650\u753b\u5e03 \xb7 \u6211\u7684\u7535\u8111</title>
<style>
*{box-sizing:border-box}body{margin:0;display:grid;min-height:100svh;place-items:center;background:#141414 radial-gradient(#333 1px,transparent 1px) 0 0/22px 22px;color:#fafafa;font:15px/1.6 system-ui,sans-serif}
main{width:min(450px,93vw);background:#202020;border:1px solid #414141;border-radius:22px;padding:26px;box-shadow:0 20px 75px #0005}
header,article{display:flex;align-items:center;justify-content:space-between;gap:10px}
header{color:#ccc;font-weight:600}header b{font-size:19px;color:#fff;padding-right:8px}
article{background:#2a2a2a;border:1px solid #404040;border-radius:14px;margin:10px 0;padding:14px}
article div{overflow-wrap:anywhere;min-width:0}h1{font-size:24px;letter-spacing:.02em;margin:23px 0 12px}
p,small,label{color:#bababa;font-size:13px}small{display:block}.on{color:#89d7ad}
input,a,button{font:inherit;font-size:14px;display:block;border-radius:10px;border:0;padding:10px 15px}
input{width:100%;background:#151515;border:1px solid #555;color:#fff;margin:5px 0 15px;font-size:16px}
a,button{cursor:pointer;background:#eee;color:#171717;font-weight:600;text-decoration:none;white-space:nowrap}
form>button{width:100%}header button,.minor{background:#333;color:#ddd;font-weight:400;padding:6px 10px;font-size:13px}
.warn{color:#ffbd8a}a:focus,button:focus,input:focus{outline:2px solid white;outline-offset:2px}
</style><main><header><span><b>\u25e9</b>\u65e0\u9650\u753b\u5e03</span>"""+body+"</main></html>").encode()


def login(message=""):
    return page("""</header><h1>\u767b\u5f55\u753b\u5e03\u8d26\u53f7</h1>""" +
                ('<p class="warn">'+html.escape(message)+'</p>' if message else "") + """
<form method="post" action="/login"><label>\u8d26\u53f7<input name="user" autocomplete="username" maxlength="32" required></label>
<label>\u5bc6\u7801<input type="password" name="password" autocomplete="current-password" maxlength="128" required></label>
<button>\u767b\u5f55\u5e76\u9009\u62e9\u7535\u8111</button></form><p>\u9996\u6b21\u4f7f\u7528\u8bf7\u5728\u7535\u8111\u7aef\u300c\u5171\u4eab\u753b\u5e03 \u2192 \u56fd\u5185\u5171\u4eab\u300d\u4e2d\u6ce8\u518c\u5e76\u7ed1\u5b9a\u7535\u8111\u3002</p>""")


class Hub:
    def __init__(self, database):
        self.db = sqlite3.connect(database)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS users (user TEXT PRIMARY KEY,salt BLOB,verifier BLOB);
        CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY,owner TEXT,name TEXT,proof TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS flags (k TEXT PRIMARY KEY);
        """)
        self.invite = secrets.token_hex(8)
        self.sessions = {}
        self.waiting = defaultdict(dict)
        self.connections = set()
        self.active = {}
        self.failures = {}
        self.next_send = 0
        self.cpu = a.Semaphore(2)

    def owner(self, key):
        item = self.sessions.get(key)
        if item and item[1] > time.monotonic():
            return item[0]

    def expire(self, key=None, device=None):
        if key:
            self.sessions.pop(key,None)
        for writer, (session, dev, other) in list(self.active.items()):
            if session == key or dev == device:
                writer.close()
                other.close()
        if device:
            for ticket, (r,w) in self.waiting.pop(device,{}).items():
                ticket.cancel()
                w.close()

    def reap(self):
        for k in list(self.sessions):
            if not self.owner(k):
                self.expire(k)
        for ip, events in list(self.failures.items()):
            if not events or events[-1] < time.monotonic()-120:
                del self.failures[ip]

    def available(self, dev):
        return any(not f.done() and not r.at_eof() and not r.exception() and not w.is_closing()
                   for f,(r,w) in self.waiting.get(dev,{}).items()) or any(
                       current==dev for _,current,_ in self.active.values())

    def devices(self, user):
        body = '<form action="/logout" method="post"><button>\u9000\u51fa\u767b\u5f55</button></form></header>'
        body += '<h1>\u9009\u62e9\u7535\u8111</h1><p>\u5f53\u524d\u8d26\u53f7 \xb7 '+html.escape(user)+'</p>'
        for dev,name in self.db.execute("SELECT id,name FROM devices WHERE owner=? ORDER BY rowid",(user,)):
            online = self.available(dev)
            body += '<article><div><strong>'+html.escape(name)+'</strong><small class="'+('on' if online else '')+'">'
            body += ('\u25cf \u5728\u7ebf' if online else '\u25cb \u79bb\u7ebf')+' \xb7 '+dev[:6]+'</small></div>'
            body += ('<a href="/d/'+dev+'/">\u8fdb\u5165\u753b\u5e03</a>' if online else '<small>\u7b49\u5f85\u8fde\u63a5</small>')+'</article>'
        return page(body+'<p>\u5728\u53e6\u4e00\u53f0\u7535\u8111\u7684\u300c\u56fd\u5185\u5171\u4eab\u300d\u4e2d\u767b\u5f55\u540c\u4e00\u8d26\u53f7\uff0c\u5373\u53ef\u6dfb\u52a0\u7535\u8111\u3002</p><a class="minor" href="/">\u5237\u65b0\u8bbe\u5907\u5217\u8868</a>')

    def reply(self, w, code, data=b"", mime="text/html; charset=utf-8", cookie=None):
        headers=[f"HTTP/1.1 {code} Response","Connection: close","Cache-Control: no-store","Content-Type: "+mime,
                 "X-Content-Type-Options: nosniff","Referrer-Policy: same-origin",
                 "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
                 f"Content-Length: {len(data)}"]
        if cookie is not None:
            headers.append(f"Set-Cookie: {COOKIE}={cookie}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age={43200 if cookie else 0}")
        if code==303:
            headers.append("Location: /")
        w.write(("\r\n".join(headers)+"\r\n\r\n").encode()+data)

    def limited(self, ip):
        now=time.monotonic()
        attempts=self.failures.setdefault(ip,deque(maxlen=12))
        if len(attempts)==12 and now-attempts[0]<60:
            return True
        attempts.append(now)
        return False

    async def credentials(self, fields, signup):
        user=fields.get("user","").strip().lower()
        password=fields.get("password","")
        if not re.fullmatch(r"[\w.-]{3,32}",user) or not 10<=len(password)<=128:
            return None
        row=self.db.execute("SELECT salt,verifier FROM users WHERE user=?",(user,)).fetchone()
        salt=row[0] if row else secrets.token_bytes(16)
        async with self.cpu:
            verifier=await a.to_thread(derive,password,salt)
        if signup:
            invite=fields.get("invite","")
            boot=fields.get("bootstrap","")
            first=(bool(re.fullmatch("[0-9a-f]{64}",boot)) and
                   hmac.compare_digest(hashlib.sha256(bytes.fromhex(boot)).hexdigest(),BOOT)
                   and not self.db.execute("SELECT 1 FROM flags WHERE k='boot'").fetchone())
            if row or not (first or hmac.compare_digest(invite.encode(),self.invite.encode())):
                return None
            with self.db:
                self.db.execute("INSERT INTO users VALUES(?,?,?)",(user,salt,verifier))
                if first:
                    self.db.execute("INSERT INTO flags VALUES('boot')")
                self.invite=secrets.token_hex(8)
            return user
        if row and hmac.compare_digest(row[1],verifier):
            return user

    async def control(self, ip, path, fields, w):
        def answer(status, **payload):
            self.reply(w,status,json.dumps(payload).encode(),"application/json")
        if path=="/unbind":
            token=fields.get("token","")
            row=self.db.execute("SELECT id FROM devices WHERE proof=?",(digest(token),)).fetchone()
            if row:
                self.expire(device=row[0])
                with self.db:
                    self.db.execute("DELETE FROM devices WHERE id=?",row)
            return answer(200,ok=True)
        name=fields.get("name","").strip()
        token=fields.get("token","")
        if not (1<=len(name)<=40 and name.isprintable() and re.fullmatch("[0-9a-f]{64}",token)):
            return answer(400,error="\u8bf7\u68c0\u67e5\u7535\u8111\u540d\u79f0")
        if self.limited(ip):
            return answer(429,error="\u5c1d\u8bd5\u6b21\u6570\u8fc7\u591a\uff0c\u8bf7\u7a0d\u540e\u91cd\u8bd5")
        user=await self.credentials(fields,path=="/register")
        if not user:
            return answer(403,error="\u6ce8\u518c\u5931\u8d25\uff0c\u8bf7\u68c0\u67e5\u9080\u8bf7\u7801\u6216\u66f4\u6362\u8d26\u53f7\u540d" if path=="/register" else "\u8d26\u53f7\u6216\u5bc6\u7801\u9519\u8bef")
        proof=digest(token)
        row=self.db.execute("SELECT id,owner FROM devices WHERE proof=?",(proof,)).fetchone()
        if row and row[1]!=user:
            return answer(403,error="\u6b64\u8bbe\u5907\u51ed\u636e\u5df2\u7ed1\u5b9a")
        if not row and self.db.execute("SELECT COUNT(*) FROM devices WHERE owner=?",(user,)).fetchone()[0]>=20:
            return answer(409,error="\u8bbe\u5907\u5df2\u8fbe\u4e0a\u9650")
        dev=row[0] if row else secrets.token_hex(12)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO devices VALUES(?,?,?,?)",(dev,user,name,proof))
        return answer(200,user=user,id=dev,name=name)

    async def ready(self, reader, writer):
        token=await a.wait_for(reader.readexactly(64),6)
        row=self.db.execute("SELECT id FROM devices WHERE proof=?",(hashlib.sha256(token).hexdigest(),)).fetchone()
        if not row:
            writer.write(b"X")
            return
        dev=row[0]
        slots=self.waiting[dev]
        for f,(r,w) in list(slots.items()):
            if f.done() or r.at_eof() or r.exception() or w.is_closing():
                slots.pop(f,None)
                f.cancel()
                w.close()
        if len(slots)>=12:
            return
        ticket=a.get_running_loop().create_future()
        slots[ticket]=(reader,writer)
        try:
            writer.write(b"R"+dev.encode())
            await a.wait_for(a.shield(ticket),40)
            await ticket.result().wait()
        finally:
            slots.pop(ticket,None)

    async def send(self, dest, data):
        when=max(time.monotonic(),self.next_send)
        self.next_send=when+len(data)/RATE
        await a.sleep(max(0,when-time.monotonic()))
        dest.write(data)
        await a.wait_for(dest.drain(),30)

    async def copy(self, reader,writer,last):
        while True:
            try:
                data=await a.wait_for(reader.read(16384),45)
            except TimeoutError:
                if time.monotonic()-last[0]>180:
                    return
                continue
            if not data:
                return
            last[0]=time.monotonic()
            await self.send(writer,data)

    async def forward(self, session, dev, r, w, head):
        # A busy PC replenishes its slots after each short request.
        for _ in range(35):
            if self.waiting.get(dev) or not self.available(dev):
                break
            await a.sleep(.08)
        if not self.owner(session):
            return self.reply(w,401)
        for ticket,(pr,pw) in list(self.waiting.get(dev,{}).items()):
            if ticket.done() or pr.at_eof() or pr.exception() or pw.is_closing():
                continue
            del self.waiting[dev][ticket]
            done=a.Event()
            ticket.set_result(done)
            self.active[w]=(session,dev,pw)
            pumps=[]
            try:
                await self.send(pw,b"H"+head)
                last=[time.monotonic()]
                pumps=[a.create_task(self.copy(r,pw,last)),a.create_task(self.copy(pr,w,last))]
                await a.wait(pumps,return_when=a.FIRST_COMPLETED)
            finally:
                for t in pumps:
                    t.cancel()
                await a.gather(*pumps,return_exceptions=True)
                self.active.pop(w,None)
                done.set()
            return
        self.reply(w,503,page('</header><h1>\u8fd9\u53f0\u7535\u8111\u6682\u65f6\u79bb\u7ebf</h1><p>\u8bf7\u786e\u8ba4\u7535\u8111\u7aef\u5df2\u5f00\u542f\u56fd\u5185\u5171\u4eab\u3002</p><a href="/">\u8fd4\u56de\u8bbe\u5907\u5217\u8868</a>'))

    async def route(self,r,w):
        if w.get_extra_info("ssl_object").selected_alpn_protocol()==ALPN:
            return await self.ready(r,w)
        ip=w.get_extra_info("peername")[0]
        block=await a.wait_for(r.readuntil(b"\r\n\r\n"),12)
        lines=block[:-4].decode("latin1").split("\r\n")
        method,path,proto=lines[0].split(" ")
        if proto!="HTTP/1.1" or method not in ("GET","POST","PUT","HEAD") or not re.fullmatch(r"/[!-~]*",path):
            return self.reply(w,400)
        headers={}
        for line in lines[1:]:
            key,val=line.split(":",1)
            key=key.lower()
            if (not re.fullmatch("[a-z0-9-]+",key) or key in headers or key in ("transfer-encoding","expect")
                or re.search(r"[\x00-\x08\x0a-\x1f\x7f]",val)):
                return self.reply(w,400)
            headers[key]=val.strip()
        if headers.get("host")!=HOST or headers.get("origin","https://"+HOST)!="https://"+HOST:
            return self.reply(w,403)
        length=headers.get("content-length","0")
        if not re.fullmatch("[0-9]{1,10}",length) or (method in ("GET","HEAD") and int(length)):
            return self.reply(w,400)
        if method in ("PUT","POST") and not headers.get("origin"):
            return self.reply(w,403)
        tokens=re.findall(r"(?:^|;\s*)"+COOKIE+r"=([0-9a-f]{64})(?:;|$)",headers.get("cookie",""))
        session=digest(tokens[0]) if len(tokens)==1 else ""
        user=self.owner(session)
        if path=="/" and method=="GET":
            return self.reply(w,200,self.devices(user) if user else login())
        if method=="POST" and path in ("/login","/logout","/bind","/register","/unbind"):
            if int(length)>4096:
                return self.reply(w,413)
            body=await a.wait_for(r.readexactly(int(length)),10)
            if path=="/logout":
                self.expire(session)
                return self.reply(w,303,cookie="")
            if path!="/login":
                fields=json.loads(body)
                if not isinstance(fields,dict) or not all(isinstance(v,str) for v in fields.values()):
                    return self.reply(w,400)
                return await self.control(ip,path,fields,w)
            if self.limited(ip) or len(self.sessions)>=512:
                return self.reply(w,429,login("\u8bf7\u7a0d\u540e\u518d\u8bd5"))
            fields={k:v[0] for k,v in parse_qs(body.decode(),max_num_fields=4).items()}
            owner=await self.credentials(fields,False)
            if not owner:
                return self.reply(w,401,login("\u8d26\u53f7\u6216\u5bc6\u7801\u4e0d\u6b63\u786e"))
            self.expire(session)
            token=secrets.token_hex(32)
            self.sessions[digest(token)]=(owner,time.monotonic()+43200)
            return self.reply(w,303,cookie=token)
        match=re.match(r"^/d/([0-9a-f]{24})/",path)
        if not match:
            return self.reply(w,404)
        if not user:
            return self.reply(w,401,login("\u8bf7\u91cd\u65b0\u767b\u5f55"))
        dev=match[1]
        if not self.db.execute("SELECT 1 FROM devices WHERE owner=? AND id=?",(user,dev)).fetchone():
            return self.reply(w,403)
        if headers.get("sec-fetch-site") not in (None,"none","same-origin"):
            return self.reply(w,403)
        # Only route a single request. Never disclose browser sessions to a PC.
        strip={"cookie","proxy-authorization","forwarded","referer","connection"}
        clean=[lines[0]]+[k+": "+v for k,v in headers.items() if k not in strip and not k.startswith(("x-forwarded-","tailscale-"))]
        clean.append("Connection: "+("Upgrade" if headers.get("upgrade","").lower()=="websocket" else "close"))
        await self.forward(session,dev,r,w,("\r\n".join(clean)+"\r\n\r\n").encode("latin1"))

    async def serve(self,r,w):
        if len(self.connections)>=220:
            w.close()
            return
        self.connections.add(w)
        try:
            await self.route(r,w)
            await a.wait_for(w.drain(),5)
        except (OSError,EOFError,a.LimitOverrunError,TimeoutError,ValueError,sqlite3.Error):
            pass
        finally:
            self.connections.discard(w)
            w.close()


def tls_context():
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT/"fullchain.pem",CERT/"privkey.pem")
    ctx.set_alpn_protocols([ALPN,"http/1.1"])
    return ctx


async def main():
    import tkinter as tk
    hub=Hub(Path(__file__).with_name("CanvasDevices.sqlite3"))
    async with await a.start_server(hub.serve,"0.0.0.0",8443,ssl=tls_context(),limit=32768,
                                   ssl_handshake_timeout=6,ssl_shutdown_timeout=3,reuse_address=False):
        window=tk.Tk()
        window.title("Infinite Canvas | Device Hub 2.2")
        window.geometry("445x230")
        status=tk.Label(window,font=("Segoe UI",12),justify="left")
        status.pack(pady=16)
        # Do not block the event loop with modal dialogs.
        code=tk.StringVar()
        tk.Button(window,text="Show / hide registration code",command=lambda:code.set("" if code.get() else hub.invite)).pack()
        tk.Label(window,textvariable=code).pack()
        stop=a.Event()
        tk.Button(window,text="Stop hub and close",command=stop.set).pack()
        window.protocol("WM_DELETE_WINDOW",stop.set)
        while not stop.is_set():
            hub.reap()
            if code.get() and code.get()!=hub.invite:
                code.set("")
            n=sum(hub.available(d) for d in hub.waiting)
            status.config(text=f"Canvas Hub 2.2   /   TLS 8443   /   Online\nConnected PCs: {n}     Requests: {len(hub.active)}\nNo media on disk   /   320 KiB/s total")
            window.update()
            await a.sleep(.2)
        window.destroy()
        for w in list(hub.connections):
            w.close()
        hub.db.close()


if __name__=="__main__":
    try:
        # The gateway uses sockets only. Avoid Windows Proactor's shutdown
        # race when a mobile browser drops speculative TLS connections.
        if sys.platform=="win32":
            a.set_event_loop_policy(a.WindowsSelectorEventLoopPolicy())
        a.run(main())
    except Exception as exc:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0,str(exc),"Canvas Hub stopped",16)

