"""Private loopback TLS integration. Only temporary workspaces and test accounts."""
import asyncio as a
import hashlib
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from mobile import relay
from mobile.server import MobileServer
from relay_trial import hub


class MultiTest(unittest.IsolatedAsyncioTestCase):
    async def test_isolation(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        gateway=hub.Hub(root/'hub.db')
        self.addCleanup(gateway.db.close)
        with patch.object(hub,"CERT",ROOT/"交付"/"selfsigned"):
            context=hub.tls_context()
        server=await a.start_server(gateway.serve,"127.0.0.1",0,ssl=context)
        port=server.sockets[0].getsockname()[1]
        endpoint=f"127.0.0.1:{port}"
        self.enterContext(patch.object(hub,"HOST",endpoint))
        self.enterContext(patch.object(relay,"HOST",endpoint))
        self.enterContext(patch.object(relay,"URL","https://"+endpoint))
        self.addCleanup(server.close)
        def device(slot):
            parent=root/slot
            parent.mkdir()
            mobile=MobileServer(0,parent,'http://127.0.0.1:8188')
            self.addCleanup(mobile.server_close)
            mobile.workspace.current={'revision':1,'workspace':{'projects':[{'id':slot}],'folders':[]}}
            obj=relay.Relay(SimpleNamespace(server=mobile,lock=threading.RLock(),data_dir=parent))
            self.addCleanup(obj.close)
            return obj
        first,second,other=map(device,"ABC")
        password=secrets.token_hex(12)
        orig=socket.getaddrinfo
        def loopback(host,*args,**kwargs):
            return orig("127.0.0.1" if host==relay.EDGE else host,*args,**kwargs)
        def call(path,method="GET",data=None,cookie="",headers=None):
            c=http.client.HTTPSConnection(relay.EDGE,port,context=relay.tls_context(),timeout=8)
            try:
                c.request(method,path,data,headers={"Host":hub.HOST,"Origin":relay.URL,"Cookie":cookie,**(headers or {})})
                r=c.getresponse()
                return r.status,r.read(),r.getheader("Set-Cookie","").split(";")[0]
            finally:
                c.close()
        async def fetch(*args,**kwargs):
            return await a.to_thread(call,*args,**kwargs)
        def profile(name,register=False,user="alice"):
            return dict(action="relay-register" if register else "relay-bind",name=name,user=user,password=password,invite=gateway.invite)
        async def online():
            for _ in range(80):
                if all(gateway.available(dev.state["id"]) for dev in (first,second,other)):
                    return
                await a.sleep(.05)
            self.fail(str([dev.status() for dev in (first,second,other)]))
        with patch.object(relay,"PORT",port),patch.object(socket,"getaddrinfo",loopback):
            with self.assertRaises(ValueError):
                await a.to_thread(first.change,{**profile("A",True),"invite":"invalid"})
            pair=root/"InfiniteCanvas"/"Relay"/"pair.bin"
            pair.parent.mkdir(parents=True)
            pair.write_bytes(secrets.token_bytes(32))
            self.enterContext(patch.object(hub,"BOOT",hashlib.sha256(pair.read_bytes()).hexdigest()))
            self.assertTrue(first.status()["first"])
            for obj,fields in [(first,{**profile('A',True),"invite":""}),(second,profile('B'))]:
                state=await a.to_thread(obj.change,fields)
                self.assertNotIn("token",state)
            with self.assertRaises(ValueError):
                await a.to_thread(other.change,{**profile("C",True,"bob"),"invite":""})
            await a.to_thread(other.change,profile('C',True,"bob"))
            await online()
            def link(dev):
                return "/d/"+dev.state["id"]+"/"
            A,B,C=map(link,(first,second,other))
            self.assertNotEqual(A,B)
            self.assertEqual((await fetch(A))[0],401)
            self.assertEqual((await fetch('/login','POST',urlencode(dict(user="alice",password="wrong"))))[0],401)
            ok,_,cookie=await fetch('/login','POST',urlencode(dict(user="alice",password=password)))
            self.assertEqual(ok,303)
            page=(await fetch("/",cookie=cookie))[1]
            self.assertIn(A.encode(),page)
            self.assertIn(B.encode(),page)
            self.assertNotIn(C.encode(),page)
            self.assertEqual((await fetch(C,cookie=cookie))[0],403)
            self.assertEqual((await fetch(B,cookie=cookie,headers={"Origin":"https://foreign.invalid"}))[0],403)
            await a.sleep(1.8)
            if os.environ.get("CANVAS_BROWSER_TEST"):
                proc=await a.to_thread(subprocess.run,["node",str(ROOT/"tests/hub_browser.cjs"),str(port)],
                        env={**os.environ,"FIXTURE_PASSWORD":password},timeout=60)
                self.assertEqual(proc.returncode,0)
                await a.sleep(1)
            html=(await fetch(A,cookie=cookie))[1]
            self.assertTrue((A+"_shared/client.js").encode() in html,str(html[:125]))
            self.assertTrue(b'2.4.23' in html)
            for module in ("roughcut.mjs","vendor/mediabunny.min.mjs"):
                status,body,*_=await fetch(A+module,cookie=cookie)
                self.assertEqual(status,200)
                self.assertGreater(len(body),1000)
            async def workspace(path):
                resp=await fetch(path+"_shared/workspace",cookie=cookie)
                self.assertEqual(resp[0],200)
                return json.loads(resp[1])["workspace"]["projects"][0]["id"]
            self.assertEqual(await a.gather(*(workspace(p) for p in [A,B,A,B])),["A","B","A","B"])
            data=secrets.token_bytes(135000)
            meta={"Content-Type":"image/png","X-Canvas-Client":"1","X-Canvas-Kind":"image"}
            self.assertEqual((await fetch(A+"_shared/assets/test","PUT",data,cookie,meta))[0],204)
            self.assertTrue((await fetch(A+"_shared/assets/test",cookie=cookie))[1]==data)
            self.assertEqual((await fetch(B+"_shared/assets/test",cookie=cookie))[0],404)
            await a.to_thread(first.change,dict(action="relay-toggle",enabled=False))
            await a.sleep(.2)
            self.assertEqual((await fetch(A,cookie=cookie))[0],503)
            self.assertEqual(await workspace(B),"B")
            await a.to_thread(first.change,dict(action="relay-toggle",enabled=True))
            await online()
            self.assertEqual(await workspace(A),"A")
            await a.to_thread(second.change,dict(action="relay-logout"))
            self.assertEqual((await fetch(B,cookie=cookie))[0],403)
            await fetch("/logout","POST",b"",cookie)
            self.assertEqual((await fetch(A,cookie=cookie))[0],401)
            for dev in (first,second,other):
                dev.close()
            await a.sleep(.25)
            self.assertNotIn(data[:32],(root/'hub.db').read_bytes())


if __name__=="__main__":
    if sys.platform=="win32":
        a.set_event_loop_policy(a.WindowsSelectorEventLoopPolicy())
    unittest.main()

