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
            output=next(n for n in ('479','49','364','370','38','331','65','106') if n in s.jobs[k])
            key='gifs' if output in ('364','106') else 'images'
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

    def test_prompt_limit(self):
        from mobile.canvas_mcp import TOOLS
        for name, model in [('generate_image','moss'), ('generate_video','h3')]:
            schema=next(t for t in TOOLS if t['name']==name)['inputSchema']
            self.assertEqual(schema['properties']['prompt']['maxLength'],50000)
            prompt='镜头🎬。'*12500
            self.assertEqual(pool.validate(dict(model=model,prompt=prompt))['prompt'],prompt)
            with self.assertRaisesRegex(ValueError,'50001.*50000'):
                pool.validate(dict(model=model,prompt=prompt+'尾'))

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

    def test_provider_defaults(self):
        a,b=self.a,self.b
        b.relay.sharing.device_defaults=({'params':{'minimax-h3-wenwu':dict(
            steps=11,clipName='provider-h3.safetensors',duration=7,combatSpeed='on',
            transitionStep=6,seed=191,chunks=5,speedValue=2)}},'')
        b.settings(dict(action='pool-save',provider=True,address=self.two.url,models='h3,relayvsr,outpaint',allow='a'*24))
        a.settings(dict(self.config,routes='PC '+('b'*24)+' h3,relayvsr,outpaint'))
        (a.refs/'test.png').write_bytes(IMG)
        (a.refs/'clip.mp4').write_bytes(VIDEO*3)
        with patch.object(pool,'remote',lambda s,t,d:b.handle(s['id'],d)):
            self.assertIn('relayvsr',a.tool('list_devices',{})['devices'][0]['workflows'])
            fields=a.tool('workflow_parameters',dict(device='PC',model='h3'))['params']
            self.assertEqual(fields['steps']['current'],11)
            self.assertEqual(fields['clipName']['current'],'provider-h3.safetensors')
            self.assertIn('beta',fields['scheduler']['options'])
            for bad in ({'steps':99999},{'model_path':'file'},{'seed':2**55},{'combatSpeed':'bad'}):
                with self.assertRaises(ValueError):
                    a.tool('generate_video',dict(prompt='动作',device='PC',params=bad))
            a.tool('generate_video',dict(prompt='动作',device='PC',params={'steps':9,'cfg':1.5,'lowresScale':0.5},references=['test.png','clip.mp4']))
            r=self.wait(1)[0]
            self.assertEqual(r['state'],'completed',r)
            g=next(iter(self.two.jobs.values()))
            for node,field,value in [('38','clip_name','provider-h3.safetensors'),('261','steps',9),('397','cfg',1.5),('397','lowres_scale',0.5),
                ('401','chunks',5),('259','value',7),('331','model',['343',0]),('397','seed',191),
                ('397','transition_step',6),('366','值',2),('265','ref_images.ref_image_0',['51',0]),
                ('263','text','动作'),('1002','delimiter','\n')]:
                self.assertEqual(g[node]['inputs'][field],value)
            self.assertEqual(a.tool('workflow_parameters',dict(device='PC',model='h3'))['params']['steps']['current'],11)
            self.assertIn('27',g)
            self.assertNotIn('49',g)
            a.tool('generate_video',dict(model='relayvsr',reference='clip.mp4',device='PC'))
            self.assertEqual(self.wait(2)[0]['state'],'completed')
            a.tool('generate_image',dict(model='outpaint',reference='test.png',left=100,device='PC'))
            self.assertEqual(self.wait(3)[0]['state'],'completed')
            self.assertEqual(list(self.two.jobs.values())[-1]['338']['inputs']['左'],100)
            self.assertFalse(b.uploads)

    def test_new_preset_discovery(self):
        extract=runpy.run_path(str(ROOT/'packaging/windows/pool_presets.py'))['extract']
        template='''    id: "future-demo",
    name: "未来模型",
    promptTargets: [{ node: "1", input: "text" }],
    workflowJson: '{"1":{"class_type":"Demo","inputs":{"text":"","steps":7}},"2":{"class_type":"SaveImage","inputs":{"images":["1",0]}}}',
    params: [
      { key: "steps", label: "步数", type: "number", min: 1, max: 40, step: 1, default: 7, node: "1", input: "steps" }
    ]
  }, {
'''
        html=(ROOT/'index.html').read_text('utf8').replace('    id: "qwen-image-21",',template+'    id: "qwen-image-21",')
        manifest=extract(html)
        (self.root/'pool_presets.json').write_text(manifest,'utf8')
        for f in ('canvas_mcp.py','pool_comfy.py'):
            (self.root/f).write_bytes((ROOT/'mobile'/f).read_bytes())
        tools=runpy.run_path(str(self.root/'canvas_mcp.py'))
        self.assertIn('future-demo',tools['image_models'])
        mod=runpy.run_path(str(self.root/'pool_comfy.py'))
        spec=mod['validate'](dict(model='future-demo',prompt='sample',params={'steps':16}))
        graph=mod['workflow'](spec)
        self.assertEqual(graph['1']['inputs'],dict(text='sample',steps=16))

    def test_presets(self):
        extracted=runpy.run_path(str(ROOT/'packaging/windows/pool_presets.py'))['extract']()
        self.assertEqual(extracted,pool_comfy.PRESETS.read_text('utf8'))
        for model in pool.MODEL:
            spec=dict(model=model,prompt='你好')
            if model in pool_comfy.EDIT:
                sample=VIDEO if model=='relayvsr' else IMG[:25]+bytes([6])+IMG[26:]
                spec['image']=base64.b64encode(sample).decode()
            if model=='outpaint':
                spec['left']=128
            graph=pool_comfy.workflow(pool.validate(spec),'upload.png' if model in pool_comfy.EDIT else '')
            if model not in pool_comfy.EDIT:
                self.assertNotIn('LoadImage',[n['class_type'] for n in graph.values()])
            self.assertNotIn('PurgeVRAM',json.dumps(graph))
            for n in graph.values():
                for v in n['inputs'].values():
                    if isinstance(v,list):
                        self.assertIn(v[0],graph)


if __name__=='__main__':
    unittest.main()

