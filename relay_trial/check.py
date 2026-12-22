"""Local test uses an isolated workspace. Live check only reads the login page and static assets."""
import asyncio as a
import hashlib
import http.client
import secrets
import ssl
import sys
import tempfile
import threading
from pathlib import Path

import canvas_edge as edge
import desktop as pc

sys.path.insert(0,str(pc.HERE.parent))


def check(code, local):
    ctx = ssl.create_default_context(cafile=str(pc.HERE/"root-ca.crt"))
    cookie = ""
    def send(method, path, status, body=None, headers=None):
        conn = http.client.HTTPSConnection(pc.EDGE, pc.PORT, context=ctx,timeout=30)
        try:
            conn.connect()
            assert hashlib.sha256(conn.sock.getpeercert(True)).hexdigest()==pc.PIN
            h = {"Host":pc.HOST,"Origin":"https://"+pc.HOST,"Cookie":cookie, **(headers or {})}
            conn.request(method,path,body,headers=h)
            response = conn.getresponse()
            data = response.read()
            assert response.status==status, (path,response.status,len(data))
            return data, response.getheader("Set-Cookie","").split(";")[0]
        finally:
            conn.close()
    login,_=send("GET","/",200)
    assert b"/_shared/sign-in" in login
    send("GET","/_shared/workspace",401)
    send("GET","/_canvas/status",403)
    send("GET","/",403,headers={"Origin":"https://invalid.example"})
    form={"Content-Type":"application/x-www-form-urlencoded"}
    if local:
        send("POST","/_shared/sign-in",401,"code=bad",form)
    _,cookie=send("POST","/_shared/sign-in",303,"code="+code,form)
    assert cookie
    css,_=send("GET","/_shared/mobile.css",200)
    assert css==(pc.HERE.parent/"mobile"/"mobile.css").read_bytes()
    print("PASS TLS, login, auth isolation, mobile CSS",len(css),flush=True)
    if local:
        body = secrets.token_bytes(300000)
        send("PUT","/_shared/assets/check",204,body,{"Content-Type":"image/png","X-Canvas-Client":"1","X-Canvas-Kind":"image"})
        assert send("GET","/_shared/assets/check",200)[0]==body
        print("PASS original byte transfer")


async def test():
    from mobile.server import MobileServer,PublicAccess
    edge.CERT = pc.HERE.parent/"交付"/"selfsigned"
    pc.EDGE = "124.221.78.91"
    real = a.open_connection
    async def loop(host,port,**kw):
        if host == pc.EDGE:
            kw['server_hostname']=pc.EDGE
        return await real("127.0.0.1",port,**kw)
    a.open_connection = loop
    import socket
    original = socket.getaddrinfo
    socket.getaddrinfo=lambda host,*args,**kw:original("127.0.0.1" if host==pc.EDGE else host,*args,**kw)
    with tempfile.TemporaryDirectory() as root:
        app=MobileServer(0,Path(root),"http://127.0.0.1:8188")
        pc.APP=app.server_port
        host="test.example.ts.net:10000"
        code=secrets.token_hex(12)
        app.set_public_access(PublicAccess(host,code,secrets.token_urlsafe(32)))
        threading.Thread(target=app.serve_forever,daemon=True).start()
        instance=edge.Edge()
        async with await a.start_server(instance.serve,"127.0.0.1",0,ssl=edge.tls_context()) as s:
            pc.PORT=s.sockets[0].getsockname()[1]
            token=(pc.STATE/"pair.bin").read_bytes()
            ctx=pc.context()
            tasks=[a.create_task(pc.worker(ctx,token,host)) for i in range(8)]
            try:
                await a.sleep(.45)
                await a.to_thread(check,code,True)
                app.set_public_access()
                await a.sleep(.3)
                def closed():
                    c=http.client.HTTPSConnection(pc.EDGE,pc.PORT,context=ssl.create_default_context(cafile=str(pc.HERE/"root-ca.crt")),timeout=5)
                    c.request("GET","/",headers={"Host":pc.HOST})
                    assert c.getresponse().status==403
                    c.close()
                await a.to_thread(closed)
                print("PASS sharing revoke")
            finally:
                for t in tasks:
                    t.cancel()
                await a.gather(*tasks,return_exceptions=True)
                app.shutdown()
                app.server_close()


if __name__=="__main__":
    if "--live" in sys.argv:
        import json
        c=http.client.HTTPConnection("127.0.0.1",8124,timeout=10)
        c.request("GET","/_canvas/share")
        check(json.loads(c.getresponse().read())["public"]["code"],False)
    else:
        a.run(test())
