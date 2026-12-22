import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from mobile import pool, pool_comfy
from mobile.relay import Relay

IMG=b'\x89PNG\r\n\x1a\n'+b'x'*300000
VIDEO=b'\0\0\0\x20ftypmp42'+b'x'*400000


class Fake(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def answer(self,data):
        raw=data if isinstance(data,bytes) else json.dumps(data).encode()
        self.send_response(200)
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def do_GET(self):
        s=self.server
        if self.path=='/queue':
            self.answer(dict(queue_running=[1] if s.busy else [],queue_pending=[]))
        elif self.path=='/object_info/CLIPLoader':
            self.answer({'CLIPLoader':{'input':{'required':{'clip_name':[['default']]}}}})
        elif self.path.startswith('/history/'):
            k=self.path.split('/')[-1]
            output=next(n for n in ('479','49','364') if n in s.jobs[k])
            key='gifs' if output=='364' else 'images'
            file='CanvasPool_01.'+('mp4' if key=='gifs' else 'png')
            self.answer({k:{'outputs':{output:{key:[dict(filename=file,type='output')]}}}})
        elif self.path.startswith('/view?'):
            self.answer(VIDEO if '.mp4' in self.path else IMG)
        else:
            self.send_error(404)
    def do_POST(self):
        raw=self.rfile.read(int(self.headers['Content-Length']))
        if self.path=='/prompt':
            d=json.loads(raw)
            self.server.jobs[d['client_id']]=d['prompt']
            if self.server.lost:
                self.close_connection=True
                return
            self.answer(dict(prompt_id=d['client_id']))
        elif self.path=='/upload/image':
            self.answer(dict(name=raw.split(b'filename="')[1].split(b'"')[0].decode()))
        else:
            self.send_error(403)


def fake():
    s=ThreadingHTTPServer(('127.0.0.1',0),Fake)
    s.busy=s.lost=False
    s.jobs={}
    s.url='http://127.0.0.1:'+str(s.server_port)
    threading.Thread(target=s.serve_forever,daemon=True).start()
    return s


def make(root,device):
    r=Relay(SimpleNamespace(data_dir=root/device))
    r.state=dict(enabled=True,id=device)
    p=r.pool=pool.Pool(r,root/device/'files')
    p.start(0)
    return p


class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.one=fake()
        self.two=fake()
        self.a=make(self.root,'a'*24)
        self.b=make(self.root,'b'*24)
        self.config=dict(action='pool-save',enabled=True,routes=f'A {self.one.url} qwen,h3\nB {self.two.url} qwen,moss',limit=4)

    def tearDown(self):
        for p in [self.a,self.b]:
            p.stop.set()
        for s in [self.one,self.two]:
            s.shutdown()
            s.server_close()
        self.temp.cleanup()

    def wait(self,n):
        until=time.time()+16
        while time.time()<until and (self.a.running or self.b.running):
            time.sleep(.08)
        rows=self.a.tool('list_jobs',{})
        self.assertEqual(len(rows),n)
        return rows

    def test_pool(self):
        self.a.settings(self.config)
        self.assertEqual(self.a.tool('list_devices',{})['devices'][0]['status'],'idle')
        params=dict(prompt='测试',count=2,request_id='retry')
        self.a.tool('generate_image',params)
        self.a.tool('generate_image',params)
        rows=self.wait(2)
        self.assertEqual({r['device'] for r in rows},{'A','B'})
        for r in rows:
            self.assertEqual(r['state'],'completed',r)
            self.assertEqual(Path(r['result']).read_bytes(),IMG)
        self.one.busy=True
        self.a.tool('generate_image',dict(prompt='x',model='moss'))
        self.assertEqual(self.wait(3)[0]['device'],'B')
        j=self.a.tool('generate_video',dict(prompt='视频'))[0]
        with self.assertRaises(ValueError):
            self.a.tool('generate_image',dict(prompt='x'))
        self.assertEqual(self.a.tool('cancel_job',dict(job_id=j['job_id']))['state'],'cancelled')
        self.assertEqual(len(self.one.jobs),1)

    def test_lost(self):
        self.one.lost=True
        self.a.settings(self.config)
        self.a.tool('generate_image',dict(prompt='x'))
        self.assertEqual(self.wait(1)[0]['state'],'uncertain')
        self.assertEqual(len(self.two.jobs),0)

    def test_forbidden(self):
        with self.assertRaises(ValueError):
            self.a.tool('generate_image',dict(prompt='x'))
        self.a.settings(self.config)
        for args in (dict(reference='../bad.jpg'),dict(workflow={}),dict(seconds=500),dict(device='unknown')):
            with self.assertRaises(ValueError):
                self.a.tool('generate_video',dict(prompt='x',**args))
        with self.assertRaises(ValueError):
            self.b.handle('a'*24,dict(op='load'))
        for url in ['https://example.com','http://user@127.0.0.1','file:///abc','http://169.254.169.254','http://192.168.1.2/other']:
            with self.assertRaises(ValueError):
                pool.address(url)

    def test_peer(self):
        a,b=self.a,self.b
        b.settings(dict(action='pool-save',provider=True,address=self.two.url,models='h3',allow='a'*24))
        a.settings(dict(self.config,routes='PC '+('b'*24)+' h3'))
        (a.refs/'test.png').write_bytes(IMG)
        with patch.object(pool,'remote',lambda s,t,d:b.handle(s['id'],d)):
            j=a.tool('generate_video',dict(prompt='视频',reference='test.png',seconds=2))[0]
            r=self.wait(1)[0]
        self.assertEqual(r['state'],'completed',r)
        self.assertEqual(Path(r['result']).read_bytes(),VIDEO)
        self.assertEqual(len(self.two.jobs),1)
        self.assertEqual(next(iter(self.two.jobs.values()))['259']['inputs']['value'],2)
        with self.assertRaises(ValueError):
            b.handle('c'*24,dict(op='chunk',offset=0,id=j['job_id']))
        b.settings(dict(action='pool-save',provider=False))
        with self.assertRaises(ValueError):
            b.handle('a'*24,dict(op='status',id=j['job_id']))

    def test_presets(self):
        extracted=runpy.run_path(str(ROOT/'packaging/windows/pool_presets.py'))['extract']()
        self.assertEqual(extracted,pool_comfy.PRESETS.read_text('utf8'))
        for model in pool.MODEL:
            graph=pool_comfy.workflow(pool.validate(dict(model=model,prompt='你好')))
            self.assertNotIn('LoadImage',[n['class_type'] for n in graph.values()])
            self.assertNotIn('PurgeVRAM',json.dumps(graph))
            for n in graph.values():
                for v in n['inputs'].values():
                    if isinstance(v,list):
                        self.assertIn(v[0],graph)


if __name__=='__main__':
    unittest.main()

