"""Desktop-only scheduler and opt-in generation worker. No general Comfy proxy."""
import base64
import hashlib
import http.client
import hmac
import json
from pathlib import Path
import re
import secrets
import socket
import threading
import time
from urllib.parse import urlsplit
from .pool_comfy import Comfy, validate, media_type, MODEL, VIDEO, EXTRA, PACK, PRESETS, MAX_REF, CHUNK, MAX_RESULT
from .server import atomic_write, json_bytes
from .canvas_mcp import TOOLS, VERSION

PEER=r'[a-f0-9]{24}'
LIMIT=1500000
DONE={'completed','failed','cancelled','uncertain'}
NAMES=dict(qwen='Qwen 2.1 生图',moss='MOSS 文生图',h3='H3 文武双全',inpaint='局部重绘',
           remove='元素移除',outpaint='扩图',seedvr2='SeedVR2 图片放大',relayvsr='H3 视频超分')
NAMES.update({k:v['name'] for k,v in EXTRA.items()})
CONFIG=dict(automatic=True,enabled=False,routes='',limit=10,provider=False,allow='',address='',models='qwen,moss,h3',hours='0-24')


def read_exact(conn,n):
    buf=bytearray()
    while len(buf)<n:
        part=conn.recv(n-len(buf))
        if not part:
            raise OSError('设备离线')
        buf.extend(part)
    return bytes(buf)


def receive(conn):
    n=int.from_bytes(read_exact(conn,4),'big')
    if not 0<n<=LIMIT:
        raise ValueError('算力消息过大')
    return json.loads(read_exact(conn,n))


def send(conn,data):
    raw=json_bytes(data)
    if len(raw)>LIMIT:
        raise ValueError('算力消息过大')
    conn.sendall(len(raw).to_bytes(4,'big')+raw)


def remote(state,target,data):
    from . import relay
    if not state.get('enabled'):
        raise ValueError('请开启国内共享')
    ctx=relay.tls_context()
    ctx.set_alpn_protocols(['canvas-pool-v1'])
    with socket.create_connection((relay.EDGE,relay.PORT),timeout=6) as raw:
        with ctx.wrap_socket(raw,server_hostname=relay.EDGE) as conn:
            relay.verify(conn)
            if conn.selected_alpn_protocol()!='canvas-pool-v1':
                raise ValueError('中转待升级')
            conn.settimeout(38)
            conn.sendall((state['token']+target).encode())
            send(conn,data)
            result=receive(conn)
            if 'error' in result:
                raise ValueError(result['error'])
            return result


def models(text):
    values=list(dict.fromkeys(text.split(',')))
    if not values or any(k not in MODEL for k in values):
        raise ValueError('模型可填 '+','.join(MODEL))
    return values


def address(url):
    if re.fullmatch(PEER,url):
        return url
    u=urlsplit(url)
    if u.scheme not in ('http','https') or not u.hostname or u.username is not None or u.query or u.fragment or u.path not in ('','/'):
        raise ValueError('请使用设备编号或已获授权的 ComfyUI 地址')
    host=u.hostname
    if host=='localhost':
        host='127.0.0.1'
    if host!='127.0.0.1' or u.port==0:
        raise ValueError('远程电脑请填写国内共享的 24 位设备编号，只有本机能填本地地址')
    ip=host
    return f'{u.scheme}://{ip}:{u.port or (443 if u.scheme=="https" else 80)}'


def routes(text):
    result={}
    seen=set()
    for line in text.splitlines():
        if not line.strip():
            continue
        items=line.split()
        if len(items)!=3 or not re.fullmatch(r'[\w.-]{1,32}',items[0]):
            raise ValueError('每行填写 设备名 地址或设备编号 模型列表')
        key,url,choices=items
        target=address(url)
        if key in result or target in seen or len(result)>=12:
            raise ValueError('设备重复或超过 12 台')
        result[key]=(target,models(choices))
        seen.add(target)
    return result


def digest(x):
    return hashlib.sha256(x.encode()).hexdigest()


def day():
    return time.strftime('%Y-%m-%d')


class Pool:
    def __init__(self,relay,folder=None):
        self.relay=relay
        self.dir=relay.sharing.data_dir/'Pool'
        self.files=folder or Path.home()/'Videos'/'画布算力池'
        self.refs=self.files/'参考素材'
        self.results=self.files/'结果'
        self.lock=threading.RLock()
        self.submit_lock=threading.Lock()
        self.stop=threading.Event()
        self.key=secrets.token_hex(32)
        self.running=set()
        self.records={}
        self.cfg=dict(CONFIG)
        self.uploads={}
        self.pending={}
        self.peers={}
        self.binding=''
        self.path=self.dir/'state.json'
        self.cursor=0
        self.broken=False
        self.migration=""
        if self.path.exists():
            try:
                data=json.loads(self.path.read_text('utf-8'))
                self.cfg.update(data['config'])
                self.records=data['jobs']
                self.binding=data.get('binding','')
                self.peers=data.get('peers',{})
                kept=[]
                for line in self.cfg['routes'].splitlines():
                    try:
                        routes(line)
                        kept.append(line)
                    except ValueError:
                        self.migration='已停用旧直连地址，请改用国内共享设备编号，确认后重新开启派单。'
                if self.migration:
                    self.cfg.update(routes='\n'.join(kept),enabled=False)
                if self.cfg['address']:
                    try:
                        if urlsplit(address(self.cfg['address'])).hostname!='127.0.0.1':
                            raise ValueError()
                    except ValueError:
                        self.cfg.update(provider=False,address='')
                        self.migration='已停用旧地址，请重新配置本机 ComfyUI。' 
            except (OSError,ValueError,KeyError,TypeError):
                self.broken=True

    def start(self,port):
        self.dir.mkdir(parents=True,exist_ok=True)
        atomic_write(self.dir/'connection.json',json_bytes(dict(port=port,key=self.key)))
        if self.broken:
            return
        with self.lock:
            for j in self.records.values():
                if j['state'] not in DONE and j.get('target'):
                    try:
                        address(j['target'])
                    except ValueError:
                        self.update(j,'uncertain',error='旧直连任务已停止跟踪，请在生成电脑核对结果')
                        continue
                if j['state']=='submitting':
                    self.update(j,'uncertain',error='提交时画布退出，请先核对 ComfyUI 历史，不自动重复提交')
                if j['state'] not in DONE:
                    self.launch(j)

    def save(self):
        if self.broken:
            raise ValueError('算力池记录需要修复')
        self.dir.mkdir(parents=True,exist_ok=True)
        atomic_write(self.path,json_bytes(dict(config=self.cfg,jobs=self.records,binding=self.binding,peers=self.peers)))

    def update(self,j,state,**extra):
        with self.lock:
            j.update(state=state,**extra)
            if state in DONE:
                j.pop('spec',None)
                (self.dir/(j['id']+'.ref')).unlink(missing_ok=True)
            self.save()

    def settings(self,data):
        with self.lock:
            if self.broken:
                raise ValueError('算力池记录需要修复')
            s=self.relay.state
            if data['action']=='pool-save':
                cfg={k:data.get(k,self.cfg[k] if k=='automatic' else v) for k,v in CONFIG.items()}
                if any(type(cfg[k])!=type(v) for k,v in CONFIG.items()) or not 1<=cfg['limit']<=500:
                    raise ValueError('每日限额须为 1–500')
                table=routes(cfg['routes'])
                if cfg['enabled'] and not table:
                    raise ValueError('至少添加一台已授权设备')
                if not re.fullmatch(r'(\d{1,2})-(\d{1,2})',cfg['hours']):
                    raise ValueError('时段格式如 8-22')
                a,b=map(int,cfg['hours'].split('-'))
                if not 0<=a<b<=24:
                    raise ValueError('时段需在 0-24 内')
                models(cfg['models'])
                peers=cfg['allow'].replace(',',' ').split()
                if any(not re.fullmatch(PEER,k) for k in peers):
                    raise ValueError('请输入 24 位调度电脑编号')
                if cfg['address'] and urlsplit(address(cfg['address'])).hostname!='127.0.0.1':
                    raise ValueError('仅支持本机 ComfyUI')
                if cfg['provider']:
                    if not peers or not s.get('enabled'):
                        raise ValueError('提供算力需开启国内共享并指定调度电脑')
                    cfg['address']=address(cfg['address'])
                    if urlsplit(cfg['address']).hostname!='127.0.0.1':
                        raise ValueError('对外提供算力只能使用本机 ComfyUI')
                if any(re.fullmatch(PEER,t) and (not s.get('enabled') or t==s.get('id')) for t,_ in table.values()):
                    raise ValueError('请开启国内共享，且不能将本机编号作为远端设备')
                cfg['owner']=s.get('id','')
                if cfg['enabled']:
                    self.refs.mkdir(parents=True,exist_ok=True)
                self.cfg=cfg
                if not cfg['automatic']:
                    self.pending.clear()
                    self.relay.sync_stop.set()
                    self.relay.sync_note=''
                self.migration=""
                self.save()
            return dict(config=self.cfg,automatic=self.auto(),peers=list(self.known().values()),notice=self.migration,device=s.get('id',''),used=self.used(),folder=str(self.files),
                        jobs=[self.public(j) for j in list(self.records.values())[-8:][::-1]])

    def used(self):
        with self.lock:
            return sum(j['day']==day() and j['state']!='cancelled' for j in self.records.values())

    def forget_account(self):
        with self.lock:
            if self.broken:
                return
            self.binding=''
            self.peers={}
            self.pending.clear()
            self.cfg.update(provider=False,allow='',owner='')
            local=[line for line in self.cfg['routes'].splitlines()
                   if line.strip() and not re.fullmatch(PEER,line.split()[1])]
            self.cfg.update(routes='\n'.join(local),enabled=self.cfg['enabled'] and bool(local))
            self.save()

    def auto(self):
        state=self.relay.state
        return bool(not self.broken and self.cfg.get('automatic') and state.get('enabled')
                    and state.get('token') and state.get('id') and hasattr(self.relay.sharing,'saved_base'))

    def known(self):
        if self.auto() and self.binding==self.relay.state.get('id'):
            return self.peers
        return {}

    def remember(self,owner,peer,name):
        with self.lock:
            if (not self.auto() or self.relay.state.get('id')!=owner or owner==peer
                    or not re.fullmatch(PEER,peer) or not isinstance(name,str)):
                raise ValueError('登录状态已改变')
            alias=re.sub(r'[^\w.-]+','_',name[:22]) or 'PC'
            existing=self.known()
            if existing.get(peer)==alias:
                return
            self.binding=owner
            self.peers={**existing,peer:alias}
            self.save()

    def challenge(self,owner,caller):
        # Only reachable over the hub's owner-checked /d/<id>/ HTTP connection.
        with self.lock:
            if (not self.auto() or owner!=self.relay.state.get('id') or owner==caller
                    or not re.fullmatch(PEER,caller)):
                raise ValueError('未开启同账号接单')
            now=time.monotonic()
            self.pending={k:v for k,v in self.pending.items() if v[0]>now}
            if len(self.pending)>=40:
                raise ValueError('请稍后重试')
            nonce=secrets.token_hex(32)
            self.pending[nonce]=(now+45,owner,caller)
            return dict(nonce=nonce,device=owner,name=self.relay.state['name'])

    def enroll(self,owner,caller,d):
        # The second leg's caller ID is supplied by the authenticated pool gateway.
        with self.lock:
            proof=self.pending.pop(d.get('nonce'),None)
            if not proof or proof[0]<time.monotonic() or proof[1:]!=(owner,caller):
                raise ValueError('设备未验证')
            self.remember(owner,caller,d['name'])
            return dict(device=owner)

    def provider_base(self,caller):
        if caller in self.known():
            return address(self.relay.sharing.saved_base())
        return self.cfg['address']

    def can_route(self,target):
        return target in self.known() or (self.cfg['enabled'] and self.relay.state.get('enabled')
                and self.cfg.get('owner')==self.relay.state.get('id')
                and any(t==target for t,_ in routes(self.cfg['routes']).values()))

    def offered(self,caller=None):
        enabled=models(self.cfg['models'])
        if self.auto() and (not caller or caller in self.known()):
            for family,extras in [('qwen',('inpaint','remove','outpaint','seedvr2')),('h3',('relayvsr',))]:
                if family in enabled:
                    enabled.extend(k for k in extras if k not in enabled)
            for code,info in EXTRA.items():
                if ('h3' if info['video'] else 'qwen') in enabled and code not in enabled:
                    enabled.append(code)
        return enabled

    def defaults(self):
        return getattr(self.relay.sharing,'device_defaults',(None,''))[0] or {}

    def apply_seed(self,spec):
        preset=json.loads(PRESETS.read_text('utf8'))['_params'][spec['model']]['id']
        value=self.defaults().get('params',{}).get(preset,{}).get('seed')
        if type(value)==int and 0<=value<2**53:
            spec['seed']=value

    def table(self):
        table=routes(self.cfg['routes']) if self.cfg['enabled'] else {}
        if not self.auto():
            return table
        targets={t for t,_ in table.values()}
        local=address(self.relay.sharing.saved_base())
        if local not in targets:
            table['本机' if '本机' not in table else '本机 (自动)']=(local,self.offered())
        for peer,name in self.known().items():
            if peer in targets:
                continue
            label=name+'-'+peer[:8]
            if label in table:
                label+=' ('+peer+')'
            table[label]=(peer,list(MODEL))
        return table

    def allowed(self,caller):
        if caller in self.known():
            return True
        cfg=self.cfg
        s=self.relay.state
        return (cfg['provider'] and s.get('enabled') and s.get('id')==cfg.get('owner')
                and caller in cfg['allow'].replace(',',' ').split())

    def check_time(self):
        a,b=map(int,self.cfg['hours'].split('-'))
        if not a<=time.localtime().tm_hour<b:
            raise ValueError('超出允许接单的时间段')

    def public(self,j):
        row={k:j[k] for k in ('model','state','seed','device','day','error','result','size','sha256') if k in j}
        return dict(row,job_id=j['id'])

    def view(self,j):
        return {k:v for k,v in self.public(j).items() if k not in ('result','device','error')}

    def incoming(self,conn,identifier):
        try:
            caller=read_exact(conn,24).decode('ascii')
            if identifier!=self.relay.state.get('id') or not (self.allowed(caller) or self.auto()):
                raise ValueError('设备未授权')
            request=receive(conn)
            data=(self.enroll(identifier,caller,request) if request.get('op')=='enroll'
                  else self.handle(caller,request))
        except ValueError:
            data={'error':'设备未授权、超额或请求无效'}
        except Exception:
            data={'error':'设备暂不可用'}
        send(conn,data)

    def expire_input(self,key):
        with self.lock:
            if key not in self.uploads:
                return
            remain=120-(time.monotonic()-self.uploads[key][0])
            if remain<=0:
                del self.uploads[key]
            else:
                timer=threading.Timer(remain+1,self.expire_input,args=(key,))
                timer.daemon=True
                timer.start()

    def handle(self,caller,d):
        if not self.allowed(caller):
            raise ValueError('设备未授权')
        op=d['op']
        if op=='parameters':
            model=d.get('model')
            if model not in self.offered(caller):
                raise ValueError('未授权该工作流')
            return Comfy(self.provider_base(caller)).parameters(model,self.defaults())
        if op=='load':
            self.check_time()
            return dict(load=Comfy(self.provider_base(caller)).load(),models=self.offered(caller),canvas=VERSION,defaults=bool(self.defaults()),
                        left=max(0,self.cfg['limit']-self.used()))
        if not re.fullmatch('[a-f0-9]{32}',d['id']):
            raise ValueError('任务编号无效')
        key=digest(caller+d['id'])[:32]
        if op=='input':
            self.check_time()
            if self.used()>=self.cfg['limit'] or d.get('model') not in self.offered(caller):
                raise ValueError('无可用额度')
            part=base64.b64decode(d['data'],validate=True)
            if not 0<len(part)<=900000:
                raise ValueError('分片无效')
            with self.lock:
                now=time.monotonic()
                self.uploads={k:v for k,v in self.uploads.items() if now-v[0]<120}
                if d['offset']==0:
                    self.uploads.pop(key,None)
                    if len(self.uploads)>=2:
                        raise ValueError('传输忙')
                    self.uploads[key]=(now,bytearray())
                    timer=threading.Timer(125,self.expire_input,args=(key,))
                    timer.daemon=True
                    timer.start()
                buf=self.uploads.get(key,(0,None))[1]
                if buf is None or len(buf)!=d['offset'] or len(buf)+len(part)>MAX_REF:
                    raise ValueError('分片偏移错误')
                buf.extend(part)
                self.uploads[key]=(now,buf)
                return dict(offset=len(buf))
        with self.lock:
            j=self.records.get(key)
            if j and j.get('caller')!=caller:
                raise ValueError('拒绝访问')
            if op=='submit' and not j:
                self.check_time()
                if d.get('input_hash'):
                    raw=self.uploads.get(key,(0,b''))[1]
                    if not raw or hashlib.sha256(raw).hexdigest()!=d['input_hash']:
                        raise ValueError('素材传输不完整')
                    d['spec']['image']=base64.b64encode(raw).decode()
                spec=validate(d['spec'])
                if d.get('inherit_seed') is True:
                    self.apply_seed(spec)
                if not self.allowed(caller) or spec['model'] not in self.offered(caller) or self.used()>=self.cfg['limit']:
                    raise ValueError('不接受此任务')
                if any(v.get('caller') and v['state'] not in DONE for v in self.records.values()):
                    return dict(state='busy')
                self.uploads.pop(key,None)
                j=self.new(key,spec,'提供算力',caller=caller)
                self.save()
                self.launch(j)
            if not j:
                raise ValueError('无此任务')
            if op=='cancel' and j['state']=='waiting':
                self.update(j,'cancelled')
            if op=='chunk' and j['state']=='completed':
                offset=d['offset']
                if type(offset)!=int or not 0<=offset<j['size']:
                    raise ValueError('文件位置无效')
                with Path(j['result']).open('rb') as f:
                    f.seek(offset)
                    return dict(data=base64.b64encode(f.read(CHUNK)).decode())
            return self.view(j)

    def new(self,key,spec,device,**extras):
        if len(self.running)>=32:
            raise ValueError('等待队列已满')
        spec=dict(spec)
        image=spec.pop('image',None)
        if image:
            atomic_write(self.dir/(key+'.ref'),base64.b64decode(image))
        j=dict(id=key,state='waiting',device=device,spec=spec,model=spec['model'],seed=spec['seed'],
               day=day(),created=time.time(),ref=bool(image),**extras)
        self.records[key]=j
        return j

    def tool(self,name,args):
        tool=next((t for t in TOOLS if t['name']==name),None)
        if not tool or not isinstance(args,dict) or set(args)-set(tool['inputSchema']['properties']):
            raise ValueError('工具或参数无效')
        if name=='workflow_parameters':
            if not isinstance(args.get('device'),str):
                raise ValueError('请指定 list_devices 中的设备名')
            model=args.get('model')
            target,enabled=self.table().get(args['device'],(None,[]))
            if not (self.cfg['enabled'] or self.auto()) or model not in enabled:
                raise ValueError('请检查设备名称和工作流权限')
            if re.fullmatch(PEER,target):
                if not self.can_route(target) or not self.probe(target).get('canvas'):
                    raise ValueError('此设备未提供参数查询，请更新远端画布至 2.4.13')
                return remote(self.relay.state,target,dict(op='parameters',model=model))
            return Comfy(target).parameters(model,self.defaults())
        if name=='list_devices':
            return self.devices()
        with self.lock:
            if not (self.cfg['enabled'] or self.auto()):
                raise ValueError('请在桌面端开启 MiaoBot 算力池')
            if name=='list_jobs':
                return [self.public(j) for j in list(self.records.values())[::-1] if not j.get('caller')][:20]
            if name.startswith('generate_'):
                return self.generate(name,dict(args))
            j=self.records.get(str(args.get('job_id')))
            if not j or j.get('caller'):
                raise ValueError('没有该机器人任务')
            if name=='cancel_job':
                if j['state']=='waiting':
                    self.update(j,'cancelled')
                elif j['state'] not in DONE:
                    return dict(self.public(j),notice='任务已交给设备，未执行全局中断')
            return self.public(j)

    def generate(self,name,args):
        self.check_time()
        count=args.pop('count',1)
        device=args.pop('device','')
        request=args.pop('request_id','')
        if type(count)!=int or not 1<=count<=4 or not isinstance(device,str) or not isinstance(request,str) or len(request)>64:
            raise ValueError('批量数量为 1–4，请检查设备和请求编号')
        if request:
            existing=[j for j in self.records.values() if j.get('request')==request]
            if existing:
                return [self.public(j) for j in existing]
        args.setdefault('model','h3' if name=='generate_video' else 'qwen')
        if not isinstance(args['model'],str) or args['model'] not in MODEL or (name=='generate_video')!=(args['model'] in VIDEO):
            raise ValueError('请按 list_devices 选择对应图片或视频工作流')
        if args['model']=='outpaint' and isinstance(args.get('params'),dict):
            args['params']=dict(args['params'])
            for side in ('left','right','top','bottom'):
                if side in args['params']:
                    if side in args:
                        raise ValueError('扩图边距重复')
                    args[side]=args['params'].pop(side)
        if 'references' in args or 'reference' in args:
            multi='references' in args
            if multi and ('reference' in args or args['model']!='h3'):
                raise ValueError('多素材仅用于文武双全，请勿同时传入 reference')
            refs=args.pop('references') if multi else [args.pop('reference')]
            if not isinstance(refs,list) or not 1<=len(refs)<=15:
                raise ValueError('素材数量无效')
            packed=bytearray(PACK if args['model']=='h3' else b'')
            for ref in refs:
                if not isinstance(ref,str) or not re.fullmatch(r'[\w .()-]{1,120}\.(png|jpg|jpeg|mp4|wav|mp3)',ref,re.I):
                    raise ValueError('请提供参考素材目录内的文件名')
                path=(self.refs/ref).resolve()
                if path.parent!=self.refs.resolve() or not path.is_file() or len(packed)+path.stat().st_size>MAX_REF:
                    raise ValueError('素材不存在或合计超过64 MB')
                buf=path.read_bytes()
                if args['model']=='h3':
                    packed.extend(len(buf).to_bytes(4,'big'))
                packed.extend(buf)
            args['image']=base64.b64encode(packed).decode()
        specs=[validate(args) for _ in range(count)]
        if self.used()+count>self.cfg['limit']:
            raise ValueError('超过今日任务限额')
        if len(self.running)+count>32:
            raise ValueError('等待队列已满')
        choices={k:v[0] for k,v in self.table().items() if (not device or device==k) and args['model'] in v[1]}
        if not choices:
            raise ValueError('没有授权此模型的设备')
        jobs=[self.new(secrets.token_hex(16),s,device or '自动',request=request,choices=choices,inherit_seed='seed' not in args and 'seed' not in args.get('params',{}),owner=self.relay.state.get('id')) for s in specs]
        self.save()
        for j in jobs:
            self.launch(j)
        return [self.public(j) for j in jobs]

    def devices(self):
        cfg=self.cfg
        if self.auto():
            self.refs.mkdir(parents=True,exist_ok=True)
        info=dict(enabled=cfg['enabled'] or self.auto(),automatic=self.auto(),daily_limit=cfg['limit'],used=self.used(),hours=cfg['hours'],
                  references=str(self.refs),devices=[])
        if not info['enabled']:
            return info
        def check(row,target):
            try:
                stat=self.probe(target)
                row.update(status='busy' if stat['load'] or self.in_use(target) else 'idle',load=stat['load'])
                if 'models' in stat:
                    row['models']=[m for m in row['models'] if m in stat['models']]
                    row['remaining']=stat['left']
                    if not stat['left']:
                        row['status']='quota'
                row['canvas']=stat.get('canvas','旧版')
                row['device_defaults']=stat.get('defaults',False)
                row['workflows']={k:(NAMES[k] if stat.get('canvas') or k!='h3' else '旧版 H3 固定参数，需更新画布') for k in row['models']}
            except Exception as exc:
                row['status']=str(exc)[:80] if isinstance(exc,ValueError) else 'offline'
        threads=[]
        for label,(target,which) in self.table().items():
            row=dict(device=label,models=which,status='timeout')
            info['devices'].append(row)
            t=threading.Thread(target=check,args=(row,target),daemon=True)
            t.start()
            threads.append(t)
        end=time.monotonic()+8
        for t in threads:
            t.join(max(0,end-time.monotonic()))
        return info

    def probe(self,target):
        if re.fullmatch(PEER,target):
            if not self.can_route(target):
                raise ValueError('需重新授权')
            return remote(self.relay.state,target,dict(op='load'))
        return dict(load=Comfy(target).load(),canvas=VERSION,defaults=bool(self.defaults()))

    def in_use(self,target):
        with self.lock:
            return any(j.get('target')==target and j['state'] not in DONE for j in self.records.values())

    def launch(self,j):
        if j['id'] in self.running:
            return
        self.running.add(j['id'])
        threading.Thread(target=self.run,args=(j,),daemon=True).start()

    def candidates(self,j):
        if j.get('caller'):
            if self.allowed(j['caller']) and j['model'] in self.offered(j['caller']):
                return [('提供算力',self.provider_base(j['caller']))]
            return []
        if not (self.cfg['enabled'] or self.auto()):
            return []
        choices=[(k,t) for k,(t,m) in self.table().items() if j['choices'].get(k)==t and j['model'] in m
                 and (not re.fullmatch(PEER,t) or (self.can_route(t) and j['owner']==self.relay.state.get('id')))]
        offset=self.cursor%max(1,len(choices))
        return choices[offset:]+choices[:offset]

    def reserve(self,j):
        choices=self.candidates(j)
        if not choices:
            raise ValueError('授权已关闭或设备已移除')
        incompatible=0
        for label,target in choices:
            if self.in_use(target):
                continue
            try:
                stat=self.probe(target)
            except Exception:
                continue
            if j['model'] not in stat.get('models',MODEL) or (not stat.get('canvas') and (j['model']=='h3' or j['spec'].get('params'))):
                incompatible+=1
                continue
            if stat['load'] or not stat.get('left',1):
                continue
            with self.lock:
                if j['state']!='waiting' or (label,target) not in self.candidates(j) or self.in_use(target):
                    return
                self.check_time()
                self.cursor+=1
                self.update(j,'submitting',device=label,target=target)
            spec=dict(j['spec'])
            peer=bool(re.fullmatch(PEER,target))
            packet=dict(op='submit',id=j['id'],spec=spec,inherit_seed=j.get('inherit_seed',False))
            if j['ref']:
                raw=(self.dir/(j['id']+'.ref')).read_bytes()
                if peer and len(raw)>900000:
                    packet['input_hash']=hashlib.sha256(raw).hexdigest()
                    for offset in range(0,len(raw),900000):
                        part=raw[offset:offset+900000]
                        ack=remote(self.relay.state,target,dict(op='input',model=j['model'],id=j['id'],
                            offset=offset,data=base64.b64encode(part).decode()))
                        if ack.get('offset')!=offset+len(part):
                            raise ValueError('素材传输异常')
                else:
                    spec['image']=base64.b64encode(raw).decode()
            if peer:
                row=remote(self.relay.state,target,packet)
                if row['state']=='busy':
                    self.update(j,'waiting',target=None)
                    continue
                self.update(j,'running',peer=True,seed=row.get('seed',j['seed']))
            else:
                if j.get('inherit_seed'):
                    self.apply_seed(spec)
                client=Comfy(target)
                client.defaults=self.defaults()
                pid=client.submit(spec,j['id'])
                self.update(j,'running',pid=pid,seed=spec['seed'])
            return

        if incompatible==len(choices):
            raise ValueError('所选设备未开放此工作流或为旧版，请更新提供端画布至 2.4.13 并检查授权')

    def fetch(self,j):
        self.results.mkdir(parents=True,exist_ok=True)
        tmp=self.results/(j['id']+'.part')
        if j.get('peer'):
            if (j['device'],j['target']) not in self.candidates(j):
                raise ValueError('设备授权已失效')
            def rpc(op,**kwargs):
                return remote(self.relay.state,j['target'],dict(op=op,id=j['id'],**kwargs))
            row=rpc('status')
            if row['state']!='completed':
                if row['state'] in DONE:
                    raise ValueError('远端任务未完成，请在提供端检查')
                return
            size=row['size']
            if type(size)!=int or not 0<size<=MAX_RESULT:
                raise ValueError('原件大小异常')
            self.update(j,'downloading')
            with tmp.open('ab') as f:
                while f.tell()<size:
                    if self.stop.is_set():
                        return
                    data=base64.b64decode(rpc('chunk',offset=f.tell())['data'],validate=True)
                    if not 0<len(data)<=min(CHUNK,size-f.tell()):
                        raise ValueError('文件分块异常')
                    f.write(data)
        else:
            api=Comfy(j['target'])
            item=api.poll(j['pid'],j['model'])
            if not item:
                return
            self.update(j,'downloading')
            size=api.request(item[0],save=tmp,timeout=90)
        with tmp.open('rb') as f:
            head=f.read(16)
            f.seek(0)
            sha=hashlib.file_digest(f,'sha256').hexdigest()
        if j.get('peer') and not hmac.compare_digest(sha,row['sha256']):
            raise ValueError('传输校验失败')
        ext=('.mp4' if head[4:8]==b'ftyp' else '.png' if head.startswith(b'\x89PNG\r\n\x1a\n') else
             '.jpg' if head.startswith(b'\xff\xd8\xff') else '.webp' if head[8:12]==b'WEBP' else '')
        if not ext or (ext=='.mp4')!=(j['model'] in VIDEO):
            raise ValueError('结果格式与工作流不符')
        dest=tmp.with_suffix(ext)
        tmp.replace(dest)
        self.update(j,'completed',result=str(dest),size=size,sha256=sha)

    def run(self,j):
        try:
            while not self.stop.is_set() and j['state'] not in DONE:
                if time.time()-j['created']>(1800 if j['state']=='waiting' else 86400):
                    raise ValueError('等待超时，请核对设备历史，不自动重复提交')
                if j['state']=='waiting':
                    with self.submit_lock:
                        self.reserve(j)
                else:
                    try:
                        self.fetch(j)
                    except (OSError,EOFError,http.client.HTTPException):
                        if self.stop.wait(5):
                            break
                if j['state'] not in DONE:
                    self.stop.wait(2 if j['state']!='waiting' else 4)
        except Exception as exc:
            msg=str(exc)[:160] if isinstance(exc,ValueError) else '设备未响应，请核对任务记录'
            uncertain=j['state']=='submitting' and not isinstance(exc,ValueError)
            self.update(j,'uncertain' if uncertain else 'failed',error=msg)
            (self.results/(j['id']+'.part')).unlink(missing_ok=True)
        finally:
            with self.lock:
                self.running.discard(j['id'])

