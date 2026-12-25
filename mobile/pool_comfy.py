"""ComfyUI adapter for the fixed Canvas workflows. No caller-supplied graphs or URLs."""
import ast
import base64
import http.client
import json
import math
import re
import secrets
from pathlib import Path
from urllib.parse import urlencode, urlsplit

RATIOS = {v.split()[0]:v for v in ('1:1 (Square)','2:3 (Portrait Photo)','3:2 (Photo)',
    '3:4 (Portrait Standard)','4:3 (Standard)','9:16 (Portrait Widescreen)','16:9 (Widescreen)',
    '21:9 (Ultrawide)')}
MODEL = {'qwen':('493','prompt','498','490','479'), 'moss':('1','text','8','13','49'),
         'h3':('263','text','252','397','364')}
EDIT = {'inpaint':('255','prompt','369','388','370'), 'remove':('118','prompt','193','373','38'),
        'outpaint':('352','value','339','357','331'), 'seedvr2':(None,None,'200','58','65'),
        'relayvsr':(None,None,'1','6','106')}
MODEL.update(EDIT)
VIDEO = ('h3','relayvsr')
MAX_RESULT = 256*1024*1024
CHUNK = 192*1024
MAX_REF = 64*1024*1024
PRESETS = Path(__file__).with_name('pool_presets.json')


EXTRA=json.loads(PRESETS.read_text('utf-8')).get('_extra',{})
for code,info in EXTRA.items():
    MODEL[code]=(None,None,info['source'],None,info['output'])
    if info['media']:
        EDIT[code]=MODEL[code]
    if info['video']:
        VIDEO+=(code,)


def metadata(model):
    return json.loads(PRESETS.read_text('utf-8'))['_params'][model]


def overrides(model,raw):
    schema=metadata(model)['schema']
    if not isinstance(raw,dict) or set(raw)-set(schema):
        raise ValueError('参数不属于此工作流，请先调用 workflow_parameters')
    values={}
    for key,value in raw.items():
        item=schema[key]
        if key=='clipName':
            if not isinstance(value,str) or not 0<len(value)<=256 or '..' in value or value.startswith(('/', '\\')) or ':' in value:
                raise ValueError('请选择远端已安装的 H3 编码器')
        elif item['type']=='select':
            if key=='aspectRatio' and isinstance(value,str):
                value=RATIOS.get(value,value)
            if type(value)==bool:
                value=str(value).lower()
            if value not in item['options']:
                raise ValueError(key+' 可选：'+', '.join(item['options']))
        elif (type(value) not in (int,float) or not item['min']<=value<=item['max']
              or not math.isfinite(value) or (item.get('step',0)>=1 and int(value)!=value)):
            raise ValueError(f"{key} 超出允许范围 {item['min']}–{item['max']}")
        values[key]=value
    return values


def validate(spec):
    if not isinstance(spec,dict) or set(spec)-{'model','prompt','ratio','seconds','seed','mp','image','left','right','top','bottom','params'}:
        raise ValueError('仅支持内置生图、视频参数')
    m = spec.get('model')
    if not isinstance(m,str) or m not in MODEL:
        raise ValueError('未知模型')
    params=overrides(m,spec.get('params',{}))
    for k,short in [('duration','seconds'),('aspectRatio','ratio'),('megapixels','mp'),('seed','seed')]:
        if k in params and short in spec:
            raise ValueError('重复参数 '+short+' 与 params.'+k)
    video = m=='h3'
    prompt = spec.get('prompt', '移除图像中的绿色区域' if m=='remove' else '')
    if isinstance(prompt,str) and len(prompt)>50000:
        raise ValueError(f'提示词共 {len(prompt)} 字符，最多允许 50000 字符')
    if not isinstance(prompt,str) or (m not in EDIT and not prompt.strip() or m=='inpaint' and not prompt.strip()):
        raise ValueError('提示词需 1–50000 字符')
    ratio = spec.get('ratio','16:9' if video else '1:1')
    mp = spec.get('mp',1)
    seed = spec.get('seed',secrets.randbelow(2**48))
    seconds = spec.get('seconds',4)
    if not isinstance(ratio,str) or ratio not in RATIOS or type(mp) not in (int,float) or not .5<=mp<=2:
        raise ValueError('不支持的比例或像素规模')
    if type(seed)!=int or not 0<=seed<2**53 or type(seconds)!=int or not 1<=seconds<=10:
        raise ValueError('无效种子或时长')
    out = dict(model=m,prompt=prompt.strip(),seed=seed)
    if 'seed' in params:
        seed=int(params.pop('seed'))
        out['seed']=seed if seed>=0 else secrets.randbelow(2**48)
    if params:
        out['params']=params
    for field in ('ratio','mp','seconds'):
        if field in spec:
            if m in EDIT or (field=='seconds' and not video):
                raise ValueError('该工作流不支持此尺寸或时长设置')
            out[field]=spec[field]
    for field in ('left','right','top','bottom'):
        if field in spec:
            if m!='outpaint' or type(spec[field])!=int or not 0<=spec[field]<=4096:
                raise ValueError('扩图边距限 0–4096 像素')
            out[field]=spec[field]
    if m=='outpaint' and not any(out.get(k) for k in ('left','right','top','bottom')):
        raise ValueError('请指定至少一侧扩图像素')
    if m in EDIT and not spec.get('image'):
        raise ValueError('请指定参考素材目录中的文件')
    if 'image' in spec:
        if (not video and m not in EDIT) or not isinstance(spec['image'],str):
            raise ValueError('该工作流不接受参考素材')
        raw=base64.b64decode(spec['image'],validate=True)
        if len(raw)>MAX_REF:
            raise ValueError('素材总计不能超过64 MB')
        if m=='h3':
            unpack(raw)
        else:
            media_type(raw,m)
        out['image']=spec['image']
    return out


def image_type(raw):
    if len(raw)<=MAX_REF:
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'png'
        if raw.startswith(b'\xff\xd8\xff'):
            return 'jpeg'
    raise ValueError('参考图限 64 MB 以内的 PNG 或 JPEG')


def media_type(raw,model):
    if model=='relayvsr' or EXTRA.get(model,{}).get('media')=='video':
        if 12<=len(raw)<=MAX_REF and raw[4:8]==b'ftyp':
            return 'mp4'
        raise ValueError('视频超分需要 64 MB 以内的 MP4')
    ext=image_type(raw)
    if model in ('remove','inpaint') and (ext!='png' or len(raw)<26 or raw[25] not in (4,6)):
        raise ValueError('重绘和移除需要带透明遮罩的 PNG，透明区域为编辑区域')
    return ext


H3_SLOTS={'image':('51','49','50','43','19','23','199','200','201'),
          'audio':('48','14','15'),'video':('27','25','26')}
PACK=b'CanvasMedia1:'

def unpack(raw):
    if not raw.startswith(PACK):
        return [(image_type(raw),raw)]
    files=[]
    pos=len(PACK)
    counts=dict.fromkeys(H3_SLOTS,0)
    while pos<len(raw):
        size=int.from_bytes(raw[pos:pos+4],'big')
        pos+=4
        if size<12 or pos+size>len(raw):
            raise ValueError('素材长度无效')
        buf=raw[pos:pos+size]
        pos+=size
        if buf[4:8]==b'ftyp':
            kind,ext='video','mp4'
        elif buf[:4]==b'RIFF' and buf[8:12]==b'WAVE':
            kind,ext='audio','wav'
        elif buf.startswith(b'ID3') or buf[:2] in (b'\xff\xfb',b'\xff\xf3',b'\xff\xf2'):
            kind,ext='audio','mp3'
        else:
            kind,ext='image',image_type(buf)
        counts[kind]+=1
        if counts[kind]>len(H3_SLOTS[kind]):
            raise ValueError('文武双全最多 9 图、3 视频、3 音频')
        files.append((ext,buf))
    if not files:
        raise ValueError('素材为空')
    return files


def desktop_h3(files):
    # Read only this installation's built-in preset. The peer cannot supply a graph.
    html=(PRESETS.parent.parent/'index.html').read_text('utf-8')
    literal=html.split('id: "minimax-h3-wenwu"',1)[1].split('workflowJson:',1)[1].splitlines()[0]
    graph=json.loads(ast.literal_eval(literal.strip().rstrip(',')))
    unused={k:list(v) for k,v in H3_SLOTS.items()}
    for kind,filename in files:
        node=unused[kind].pop(0)
        graph[node]['inputs'][kind]=filename
    removed={node for nodes in unused.values() for node in nodes}
    for node in removed:
        del graph[node]
    inputs=graph['265']['inputs']
    for field,value in list(inputs.items()):
        if isinstance(value,list) and str(value[0]) in removed:
            del inputs[field]
    # Keep GPU cache policy local and isolate the output filename for the collector.
    graph.pop('999',None)
    output=graph['364']['inputs']
    output.pop('videopreview',None)
    output.update(filename_prefix='CanvasPool',save_metadata=False)
    return graph


def workflow(spec, name='', defaults=None):
    m=spec['model']
    catalog=json.loads(PRESETS.read_text('utf-8'))
    graph=desktop_h3(([('image',name)] if name else []) if isinstance(name,str) else name) if m=='h3' else catalog[m]
    meta=catalog['_params'][m]
    pp={k:v['default'] for k,v in meta['schema'].items()}
    pp.update((defaults or {}).get('params',{}).get(meta['id'],{}))
    pp.update(spec.get('params',{}))
    text,field,size,noise,output=MODEL[m]
    for key,(node,slot) in meta['fields'].items():
        if node not in graph or key not in pp or key=='seed':
            continue
        value=pp[key]
        if isinstance(value,(str,int,float)):
            graph[node]['inputs'][slot]={'true':True,'false':False}.get(value,value)
    if m in EXTRA:
        info=EXTRA[m]
        for node,slot in info['prompts']:
            graph[node]['inputs'][slot]=spec['prompt']
        if info['source']:
            graph[info['source']]['inputs']['file' if info['media']=='video' else 'image']=name
        for k,slot,value in [('seed','seed',spec['seed']),('aspectRatio','ratio',RATIOS.get(spec.get('ratio'))),('megapixels','mp',spec.get('mp'))]:
            if k in meta['fields'] and value is not None:
                node,field=meta['fields'][k]
                graph[node]['inputs'][field]=value
        return graph
    if text:
        graph[text]['inputs'][field]=spec['prompt']
    graph[noise]['inputs']['seed']=spec['seed']
    if m in EDIT:
        if not name:
            raise ValueError('缺少素材')
        graph[size]['inputs']['file' if m=='relayvsr' else 'image']=name
        if m=='outpaint':
            bounds=graph['338']['inputs']
            for k,side in zip(('left','right','top','bottom'),'左右上下'):
                bounds[side]=spec.get(k,0)
            bounds['最大输出长边']=pp.get('outpaintMax',5120)
            bounds['整除数']=int(pp.get('outpaintMultiple',0))
            graph['337']['inputs']['值']=pp.get('outpaintSamplingMax',2048)
        return graph
    if 'ratio' in spec:
        graph[size]['inputs']['aspect_ratio']=RATIOS[spec['ratio']]
    if 'mp' in spec:
        graph[size]['inputs']['megapixels']=spec['mp']
    if m=='moss' and pp.get('modelSwitchValue')=='base':
        graph.update(catalog['_base'])
        graph['19']['inputs']['model']=['99',0]
        for k in ('12','95'):
            graph.pop(k,None)
    if m=='h3':
        if pp.get('combatSpeed')!='on':
            graph.pop('343',None)
            graph['331']['inputs']['model']=['345',0]
        if 'seconds' in spec:
            graph['259']['inputs']['value']=spec.get('seconds',4)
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

    def encoders(self):
        choices=self.request('/object_info/CLIPLoader')['CLIPLoader']['input']['required']['clip_name'][0]
        return [v for v in choices if isinstance(v,str) and len(v)<=256 and 'h3' in v.lower()
                and not v.startswith(('/', '\\')) and ':' not in v and '..' not in v][:200] if isinstance(choices,list) else []

    def parameters(self,model,defaults):
        meta=metadata(model)
        schema=meta['schema']
        pp=defaults.get('params',{}).get(meta['id'],{})
        for key,field in schema.items():
            field['current']=pp.get(key,field['default'])
        if model=='h3':
            try:
                schema['clipName']['options']=self.encoders()
            except (ValueError,OSError,KeyError,TypeError,IndexError,http.client.HTTPException):
                schema['clipName']['options']=[]
        if model=='outpaint':
            for key in ('left','right','top','bottom'):
                schema[key]=dict(type='number',min=0,max=4096,step=1,current=0,label=key+' (px)')
        media=EXTRA.get(model,{}).get('media','video' if model=='relayvsr' else 'image' if model in EDIT else '')
        return dict(model=model,preset=meta['id'],tool='generate_video' if model in VIDEO else 'generate_image',
                    required_reference=media,params=schema)

    def upload(self,raw,ext,tag=''):
        boundary='Canvas'+secrets.token_hex(16)
        name=secrets.token_hex(16)+tag+'.'+ext
        mime={'mp4':'video/mp4','mp3':'audio/mpeg','wav':'audio/wav'}.get(ext,'image/'+ext)
        body=(f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
              +raw+f'\r\n--{boundary}--\r\n'.encode())
        if self.request('/upload/image',body,'multipart/form-data; boundary='+boundary,60)['name']!=name:
            raise ValueError('参考素材上传异常')
        return name

    def submit(self,spec,job):
        name=''
        defaults=getattr(self,'defaults',None)
        requested=spec.get('params',{}).get('clipName')
        if requested and requested not in self.encoders():
            raise ValueError('执行设备未安装选定的 H3 编码器')
        if spec.get('image'):
            raw=base64.b64decode(spec['image'],validate=True)
            if spec['model']=='h3':
                name=[]
                for ext,buf in unpack(raw):
                    kind='video' if ext=='mp4' else 'audio' if ext in ('wav','mp3') else 'image'
                    name.append((kind,self.upload(buf,ext)))
            else:
                tag='__ghm-original-green-50-1-0-goohai' if spec['model'] in ('inpaint','remove') else ''
                name=self.upload(raw,media_type(raw,spec['model']),tag)
        pid=self.request('/prompt',{'prompt':workflow(spec,name,defaults=defaults),'client_id':job},timeout=60)['prompt_id']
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
                if (item.get('type')=='output' and ext in (('.mp4',) if model in VIDEO else ('.png','.jpg','.jpeg','.webp'))
                    and file.startswith('CanvasPool') and not re.search(r'[/\\:]',file) and not item.get('subfolder')):
                    return '/view?'+urlencode(dict(filename=file,type='output')),ext
        raise ValueError('未找到该任务的最终文件')

    def remove_pending(self,pid):
        q=self.request('/queue')
        if any(v[1]==pid for v in q['queue_pending']):
            self.request('/queue',{'delete':[pid]})
            return True
        return False

