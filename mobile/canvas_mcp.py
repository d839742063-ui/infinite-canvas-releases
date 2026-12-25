"""Infinite Canvas MCP stdio adapter. Start with the desktop Python runtime, -I -B."""
import http.client
import json
import os
import sys
from pathlib import Path

VERSION='2.4.13'
BASE=Path(os.environ.get('LOCALAPPDATA',Path.home()))/'InfiniteCanvasMobilePreview'/'Pool'
string={'type':'string'}
job={'job_id':dict(string,description='提交时返回的任务号')}
common={
    'params':dict(type='object',description='仅本次覆盖。先调用 workflow_parameters 查询指定设备和模型的参数名、可选值和范围，未指定项继承执行端设置。'),
    'prompt':dict(string,minLength=1,maxLength=50000),
    'ratio':dict(string,enum=['1:1','2:3','3:2','3:4','4:3','9:16','16:9','21:9']),
    'mp':dict(type='number',minimum=.5,maximum=2),
    'seed':dict(type='integer',minimum=0,maximum=2**53-1),
    'device':dict(string,description='留空自动选择，或填 list_devices 返回的设备别名'),
    'request_id':dict(string,description='同一请求重试必须使用同一编号，避免重复生成',maxLength=64)
}


def tool(name,description,properties,required=()):
    return dict(name=name,description=description,inputSchema=dict(type='object',properties=properties,
        required=list(required),additionalProperties=False))


catalog=Path(__file__).with_name('pool_presets.json')
extra=json.loads(catalog.read_text('utf8')).get('_extra',{}) if catalog.exists() else {}
image_models=['qwen','moss','inpaint','remove','outpaint','seedvr2']+[k for k,v in extra.items() if not v['video']]
video_models=['h3','relayvsr']+[k for k,v in extra.items() if v['video']]
TOOLS=[
    tool('list_devices','只读。列出已授权的算力设备、工作流、空闲状态和今日任务限额。',{}),
    tool('workflow_parameters','只读。按设备查询画布工作流的参数、当前值、范围和选项。使用返回的英文参数名传入生成工具的 params。',dict(device=string,model=dict(string,enum=image_models+video_models)),['device','model']),
    tool('generate_image','指定 list_devices 的 device。qwen/moss 文生图；inpaint 局部重绘、remove 移除需透明遮罩 PNG；outpaint 扩图需边距像素；seedvr2 图片放大。编辑需 reference，使用提供端参数。',dict(common,
        model=dict(string,enum=image_models),
        reference=dict(string,description='参考素材目录的 PNG/JPG 文件名，最大64 MB'),
        **{k:dict(type='integer',minimum=0,maximum=4096) for k in ('left','right','top','bottom')},
        count=dict(type='integer',minimum=1,maximum=4))),
    tool('generate_video','指定设备。h3 使用提供端文武双全初始参数，需提示词，可选多图、音频及视频，按类型和顺序用 <Picture 1> 等引用；relayvsr 视频超分仅需 MP4。先查 list_devices，旧版设备需升级。',dict(common,
        model=dict(string,enum=video_models),
        references=dict(type='array',items=string,minItems=1,maxItems=15,description='仅H3，目录中文件名，最多9张PNG/JPG、3段MP4和3段WAV/MP3，合计64 MB'),
        seconds=dict(type='integer',minimum=1,maximum=10),
        reference=dict(string,description='参考素材目录的 PNG/JPG 或 MP4 文件名，最大64 MB'))),
    tool('list_jobs','查看本机机器人最近 20 个生成任务及结果。',{}),
    tool('job_status','查询任务。等待或执行中请稍后再查，切勿重复提交。完成时返回本地原文件路径。',job,job),
    tool('get_result','获取已下载的图片或视频原件路径。未完成时返回当前阶段。',job,job),
    tool('cancel_job','取消尚在等待的机器人任务。不会中断其他任务或正在运算的显卡。',job,job)
]


def call(name,args):
    try:
        auth=json.loads((BASE/'connection.json').read_text('utf-8'))
    except FileNotFoundError:
        if name=='list_devices':
            return dict(enabled=False,devices=[],notice='MCP 已连接，尚未启动画布 2.4.13 或更高版本。请打开桌面画布并登录国内共享。')
        raise
    client=http.client.HTTPConnection('127.0.0.1',int(auth['port']),timeout=40)
    try:
        client.request('POST','/_canvas/pool',json.dumps(dict(name=name,args=args)).encode(),
                       {'Content-Type':'application/json','X-Canvas-Pool':auth['key']})
        response=client.getresponse()
        data=json.loads(response.read())
        if response.status!=200:
            raise ValueError(data.get('error','算力池不可用'))
        return data
    finally:
        client.close()


def reply(req):
    if not isinstance(req,dict) or 'id' not in req:
        return
    out=dict(jsonrpc='2.0',id=req['id'])
    method=req.get('method')
    p=req.get('params') or {}
    if method=='initialize':
        version=p.get('protocolVersion')
        out['result']=dict(protocolVersion=version if version in ('2024-11-05','2025-03-26','2025-06-18','2025-11-25') else '2025-11-25',
                           capabilities={'tools':{}},serverInfo=dict(name='canvas-pool',version=VERSION))
    elif method=='ping':
        out['result']={}
    elif method=='tools/list':
        out['result']={'tools':TOOLS}
    elif method=='tools/call':
        try:
            data=call(p['name'],p.get('arguments',{}))
            message=json.dumps(data,ensure_ascii=False)
            error=False
        except ValueError as e:
            message=str(e)
            error=True
        except Exception:
            message='请先启动无限画布桌面版，在「共享画布 → MiaoBot 算力池」检查连接。提交超时请先查任务列表。'
            error=True
        out['result']=dict(content=[dict(type='text',text=message)],isError=error)
    else:
        out['error']=dict(code=-32601,message='Method not found')
    return out


if __name__=='__main__':
    for line in sys.stdin.buffer:
        try:
            answer=reply(json.loads(line))
        except Exception:
            answer=dict(jsonrpc='2.0',id=None,error=dict(code=-32600,message='Invalid request'))
        if answer is not None:
            sys.stdout.buffer.write(json.dumps(answer,ensure_ascii=False).encode()+b'\n')
            sys.stdout.buffer.flush()

