"""Headless startup smoke test on loopback with a copy of the release and a temporary DB."""
import asyncio as a
from pathlib import Path
import runpy, tempfile, unittest, shutil, ssl, socket, json, xml.etree.ElementTree as ET
import sys, threading
import base64
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from mobile import relay, pool
sys.path.insert(0,str(ROOT/'tests'))
from test_canvas_pool import fake, IMG, VIDEO


class BootTest(unittest.IsolatedAsyncioTestCase):
    async def test_boot(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for name in ('CanvasStartup.pyw','CanvasHub.pyw'):
            shutil.copy(ROOT/'relay_trial'/name, base)
        runner = runpy.run_path(str(base/'CanvasStartup.pyw'))
        with self.assertRaises(ValueError):
            runner["load"]()
        runner["DB"].touch()
        api=runner["load"]()
        xml=ET.fromstring(runner['task']('local\\Admin','C:\\Test & Path\\pythonw.exe'))
        self.assertEqual(xml.findtext('.//{*}Delay'),'PT15S')
        self.assertEqual(xml.findtext('.//{*}LogonType'),'S4U')
        self.assertEqual(xml.findtext('.//{*}ExecutionTimeLimit'),'PT0S')
        self.assertIn('--serve',xml.findtext('.//{*}Arguments'))
        api['tls_context'].__globals__['CERT']=ROOT/'交付'/'selfsigned'
        ctx=ssl.create_default_context(cafile=str(ROOT/'mobile'/'relay-ca.crt'))
        with socket.socket() as s:
            s.bind(('127.0.0.1',0))
            port=s.getsockname()[1]
        async def call(path, fields=None):
            r,w=await a.open_connection('127.0.0.1',port,ssl=ctx,server_hostname=api["HOST"].split(':')[0])
            body=json.dumps(fields).encode() if fields else b''
            method="POST" if fields else "GET"
            headers=f"{method} {path} HTTP/1.1\r\nHost: {api['HOST']}\r\nOrigin: https://{api['HOST']}\r\nContent-Length: {len(body)}\r\n\r\n"
            w.write(headers.encode()+body)
            reply=await a.wait_for(r.read(),5)
            w.close()
            await w.wait_closed()
            return int(reply.split()[1])
        async def start():
            runner['CHECK'].write_text('')
            proc=a.create_task(runner["serve"](api,"127.0.0.1",port))
            await a.sleep(.65)
            if proc.done():
                await proc
            self.assertIn('Online',runner['CHECK'].read_text())
            return proc
        async def stop(proc):
            proc.cancel()
            with self.assertRaises(a.CancelledError):
                await proc
        job=await start()
        try:
            self.assertEqual(await call('/'),200)
            test=dict(name='machine1',user='testcase',password='test-fixture-only',token='1'*64,invite='fixture')
            self.assertEqual(await call('/register',test),403)
            runner['OFFER'].write_text(runner['sha']('fixture'))
            await a.sleep(.8)
            self.assertFalse(runner['OFFER'].exists())
            self.assertEqual(await call('/register',test),200)
            self.assertEqual(await call('/register',dict(test,user='second',token='2'*64)),403)
        finally:
            await stop(job)
        job=await start()
        try:
            self.assertEqual(await call('/bind',dict(test,token='3'*64)),200)
            original=socket.getaddrinfo
            def resolve(host,*args,**kwargs):
                return original('127.0.0.1' if host==relay.EDGE else host,*args,**kwargs)
            with patch.object(relay,'PORT',port),patch.object(socket,'getaddrinfo',resolve):
                runner['OFFER'].write_text(runner['sha']('another'))
                await a.sleep(.7)
                self.assertEqual(await call('/register',dict(test,invite='another',user='bob',token='2'*64)),200)
                await self.auto_workers(base,test)
                worker=relay.Relay(SimpleNamespace(data_dir=base,server=True,lock=threading.RLock()))
                worker.pool=pool.Pool(worker,base/'outputs')
                worker.pool.start(0)
                client=dict(token='1'*64,enabled=True)
                def identity(token):
                    import sqlite3
                    db=sqlite3.connect(runner['DB'])
                    try:
                        return db.execute('SELECT id FROM devices WHERE proof=?',(runner['sha'](token),)).fetchone()[0]
                    finally:
                        db.close()
                target=identity('3'*64)
                worker.state=dict(id=target,token='3'*64,enabled=True)
                worker.start()
                try:
                    await a.sleep(.8)
                    with self.assertRaises((OSError,ValueError)):
                        await a.to_thread(pool.remote,client,target,dict(op='load'))
                    worker.pool.settings(dict(action='pool-save',provider=True,address='http://127.0.0.1:8188',allow=identity('1'*64)))
                    with patch.object(pool.Comfy,'load',return_value=2):
                        row=await a.to_thread(pool.remote,client,target,dict(op='load'))
                        self.assertEqual(row['load'],2)
                        with self.assertRaises((OSError,ValueError)):
                            await a.to_thread(pool.remote,dict(client,token='9'*64),target,dict(op='load'))
                    backend=fake()
                    try:
                        worker.pool.settings(dict(action='pool-save',provider=True,address=backend.url,allow=identity('1'*64)))
                        async def rpc(op,**params):
                            return await a.to_thread(pool.remote,client,target,dict(op=op,id='5'*32,**params))
                        spec=dict(model='h3',prompt='two devices',seconds=1,image=base64.b64encode(IMG).decode())
                        row=await rpc('submit',spec=spec)
                        for _ in range(18):
                            if row['state'] in pool.DONE:
                                break
                            await a.sleep(.4)
                            row=await rpc('status')
                        self.assertEqual(row['state'],'completed',row)
                        data=bytearray()
                        while len(data)<row['size']:
                            result=await rpc('chunk',offset=len(data))
                            data.extend(base64.b64decode(result['data']))
                        self.assertEqual(bytes(data),VIDEO)
                        self.assertEqual(len(backend.jobs),1)
                    finally:
                        worker.pool.stop.set()
                        await a.to_thread(backend.shutdown)
                        backend.server_close()
                finally:
                    worker.close()
        finally:
            await stop(job)


    async def auto_workers(self,base,test):
        from mobile.desktop_sharing import DesktopSharing
        backend=fake()
        main=DesktopSharing(base/'main')
        gpu=DesktopSharing(base/'gpu')
        try:
            for pc in (main,gpu):
                pc.data_dir.mkdir(exist_ok=True)
                pc.relay.pool=pool.Pool(pc.relay,pc.data_dir/'results')
                pc.relay.pool.start(0)
            gpu.set_device_comfy(backend.url)
            main.set_device_comfy(backend.url)
            async def bind(pc,name):
                await a.to_thread(pc.relay.change,dict(test,action='relay-bind',name=name))
                for _ in range(80):
                    if pc.relay.online:
                        return
                    await a.sleep(.1)
                self.fail(pc.relay.error)
            await bind(main,'调度')
            await bind(gpu,'4090 测试')
            left,right=main.relay.pool,gpu.relay.pool
            source,target=main.relay.state['id'],gpu.relay.state['id']
            for _ in range(80):
                if left.allowed(target) and right.allowed(source):
                    break
                await a.sleep(.1)
            self.assertTrue(right.allowed(source),gpu.relay.sync_note)
            self.assertTrue(left.allowed(target),main.relay.sync_note)
            self.assertNotIn(test['password'],right.path.read_text('utf-8'))
            self.assertTrue(pool.Pool(gpu.relay).allowed(source))
            self.assertFalse(right.allowed('f'*24))
            other=await a.to_thread(relay.portal,'/login',form=dict(user='bob',password=test['password']))
            with self.assertRaises(ValueError):
                await a.to_thread(relay.portal,'/d/'+target+'/_shared/pool-enroll',other,caller=source)
            with self.assertRaises((OSError,ValueError)):
                await a.to_thread(pool.remote,dict(enabled=True,token='2'*64),target,dict(op='load'))
            proof=right.challenge(target,source)
            request=dict(name='a',nonce=proof['nonce'])
            with self.assertRaises(ValueError):
                right.enroll(target,'f'*24,request)
            with self.assertRaises(ValueError):
                right.enroll(target,source,request)
            devices=await a.to_thread(left.tool,'list_devices',{})
            item=next(v for v in devices['devices'] if v['device'].startswith('4090'))
            self.assertEqual(item['status'],'idle',item)
            for kind,expected in [('image',IMG),('video',VIDEO)]:
                row=left.tool('generate_'+kind,dict(prompt='test',device=item['device']))[0]
                for _ in range(120):
                    row=left.tool('job_status',dict(job_id=row['job_id']))
                    if row['state'] in pool.DONE:
                        break
                    await a.sleep(.1)
                self.assertEqual(row['state'],'completed',row)
                self.assertEqual(Path(row['result']).read_bytes(),expected)
            self.assertEqual(len(backend.jobs),2)
            right.settings(dict(action='pool-save',automatic=False))
            self.assertFalse(right.allowed(source))
            self.assertFalse(pool.Pool(gpu.relay).auto())
            right.settings(dict(action='pool-save',automatic=True))
            self.assertTrue(right.allowed(source))
            await a.to_thread(gpu.relay.change,dict(action='relay-toggle',enabled=False))
            self.assertFalse(right.allowed(source))
            await a.to_thread(gpu.relay.change,dict(action='relay-logout'))
            self.assertFalse(right.auto())
            self.assertFalse(right.peers)
            self.assertFalse(right.allowed(source))
        finally:
            for pc in (gpu,main):
                pc.relay.pool.stop.set()
                await a.to_thread(pc.close)
            await a.to_thread(backend.shutdown)
            backend.server_close()


if __name__ == "__main__":
    unittest.main()

