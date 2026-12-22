"""ComfyUI adapter for the fixed Canvas workflows. No caller-supplied graphs or URLs."""
import base64
import http.client
import json
import re
import secrets
from pathlib import Path
from urllib.parse import urlencode, urlsplit

RATIOS = {v.split()[0]:v for v in ('1:1 (Square)','2:3 (Portrait Photo)','3:2 (Photo)',
    '3:4 (Portrait Standard)','4:3 (Standard)','9:16 (Portrait Widescreen)','16:9 (Widescreen)',
    '21:9 (Ultrawide)')}
MODEL = {'qwen':('493','prompt','498','490','479'), 'moss':('1','text','8','13','49'),
         'h3':('263','text','252','397','364')}
MAX_RESULT = 256*1024*1024
CHUNK = 192*1024
MAX_REF = 1024*1024
PRESETS = Path(__file__).with_name('pool_presets.json')


def validate(spec):
    if not isinstance(spec,dict) or set(spec)-{'model','prompt','ratio','seconds','seed','mp','image'}:
        raise ValueError('仅支持内置生图、视频参数')
    m = spec.get('model')
    if not isinstance(m,str) or m not in MODEL:
        raise ValueError('未知模型')
    video = m=='h3'
    prompt = spec.get('prompt')
    if not isinstance(prompt,str) or not 1<=len(prompt.strip())<=4000:
        raise ValueError('提示词需 1–4000 字')
    ratio = spec.get('ratio','16:9' if video else '1:1')
    mp = spec.get('mp',1)
    seed = spec.get('seed',secrets.randbelow(2**48))
    seconds = spec.get('seconds',4)
    if not isinstance(ratio,str) or ratio not in RATIOS or type(mp) not in (int,float) or not .5<=mp<=2:
        raise ValueError('不支持的比例或像素规模')
    if type(seed)!=int or not 0<=seed<2**53 or type(seconds)!=int or not 1<=seconds<=10:
        raise ValueError('无效种子或时长')
    out = dict(model=m,prompt=prompt.strip(),ratio=ratio,mp=mp,seed=seed)
    if video:
        out['seconds']=seconds
    if 'image' in spec:
        if not video or not isinstance(spec['image'],str):
            raise ValueError('仅 H3 支持参考图')
        image_type(base64.b64decode(spec['image'],validate=True))
        out['image']=spec['image']
    return out


def image_type(raw):
    if len(raw)<=MAX_REF:
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'png'
        if raw.startswith(b'\xff\xd8\xff'):
            return 'jpeg'
    raise ValueError('参考图限 1 MB 以内的 PNG 或 JPEG')


def workflow(spec, name='', encoder=''):
    m=spec['model']
    graph=json.loads(PRESETS.read_text('utf-8'))[m]
    text,field,size,noise,output=MODEL[m]
    graph[text]['inputs'][field]=spec['prompt']
    graph[size]['inputs'].update(aspect_ratio=RATIOS[spec['ratio']],megapixels=spec['mp'])
    graph[noise]['inputs']['seed']=spec['seed']
    if m=='h3':
        graph['259']['inputs']['value']=spec['seconds']
        if encoder:
            graph['38']['inputs']['clip_name']=encoder
        if name:
            graph['51']['inputs']['image']=name
        else:
            del graph['51']
            del graph['265']['inputs']['ref_images.ref_image_0']
    return graph


class Comfy:
    def __init__(self, address):
        self.url=urlsplit(address)
        if self.url.scheme not in ('http','https') or self.url.hostname != "127.0.0.1" or self.url.username is not None or self.url.query or self.url.fragment:
            raise ValueError('无效的 ComfyUI 地址')

    def request(self,path,body=None,ctype='application/json',timeout=12,save=None):
        u=self.url
        cls=http.client.HTTPSConnection if u.scheme=='https' else http.client.HTTPConnection
        c=cls(u.hostname,u.port,timeout=timeout)
        if isinstance(body,dict):
            body=json.dumps(body).encode()
        try:
            c.request('POST' if body is not None else 'GET',u.path.rstrip('/')+path,body,{'Content-Type':ctype})
            r=c.getresponse()
            if r.status!=200:
                if r.status==400 and path=='/prompt':
                    try:
                        errors=json.loads(r.read(65536)).get('node_errors',{})
                        bad=', '.join(str(k) for k in errors if str(k).isdigit())[:80]
                    except ValueError:
                        bad=''
                    raise ValueError('工作流校验失败，请核对模型和节点 '+bad)
                raise OSError('ComfyUI HTTP '+str(r.status))
            if save:
                size=0
                with save.open('wb') as f:
                    while part:=r.read(65536):
                        size+=len(part)
                        if size>MAX_RESULT:
                            raise ValueError('结果超过 256 MB')
                        f.write(part)
                if size==0 or (r.length is not None and r.length>0):
                    raise OSError('文件不完整')
                return size
            raw=r.read(16*1024*1024)
            return json.loads(raw) if raw else {}
        finally:
            c.close()

    def load(self):
        q=self.request('/queue',timeout=4)
        return len(q['queue_running'])+len(q['queue_pending'])

    def submit(self,spec,job):
        name=encoder=''
        if spec['model']=='h3':
            clips=self.request('/object_info/CLIPLoader')['CLIPLoader']['input']['required']['clip_name'][0]
            if isinstance(clips,list):
                encoder=next((n for n in clips if n.endswith('qwen3vl_32b_minimax_h3_ultra_uncensored_heretic_int8_convrot.safetensors')),'')
        if spec.get('image'):
            raw=base64.b64decode(spec['image'],validate=True)
            ext=image_type(raw)
            boundary='Canvas'+secrets.token_hex(16)
            name=secrets.token_hex(16)+'.'+ext
            body=(f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\nContent-Type: image/{ext}\r\n\r\n'.encode()
                  +raw+f'\r\n--{boundary}--\r\n'.encode())
            if self.request('/upload/image',body,'multipart/form-data; boundary='+boundary,60)['name']!=name:
                raise ValueError('参考图上传异常')
        pid=self.request('/prompt',{'prompt':workflow(spec,name,encoder),'client_id':job},timeout=60)['prompt_id']
        if not re.fullmatch('[a-zA-Z0-9_-]{1,128}',pid):
            raise ValueError('ComfyUI 未返回有效任务号')
        return pid

    def poll(self,pid,model):
        h=self.request('/history/'+pid).get(pid)
        if not h:
            return None
        if h.get('status',{}).get('status_str')=='error':
            raise ValueError('ComfyUI 执行失败，请检查该电脑的模型和显存')
        outputs=h.get('outputs',{}).get(MODEL[model][-1],{})
        for k in ('gifs','videos','images'):
            for item in outputs.get(k,[]):
                if not isinstance(item,dict):
                    continue
                file=item.get('filename','')
                ext=Path(file).suffix.lower()
                if (item.get('type')=='output' and ext in (('.mp4',) if model=='h3' else ('.png','.jpg','.jpeg','.webp'))
                    and file.startswith('CanvasPool') and not re.search(r'[/\\:]',file) and not item.get('subfolder')):
                    return '/view?'+urlencode(dict(filename=file,type='output')),ext
        raise ValueError('未找到该任务的最终文件')

    def remove_pending(self,pid):
        q=self.request('/queue')
        if any(v[1]==pid for v in q['queue_pending']):
            self.request('/queue',{'delete':[pid]})
            return True
        return False

