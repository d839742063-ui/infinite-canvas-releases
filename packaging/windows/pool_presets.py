"""Extract only trusted generation paths from the desktop's built-in presets."""
import ast
import re
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'mobile' / 'pool_presets.json'


def schema(fields):
    result={}
    for block in fields.split('{ key: "')[1:]:
        key=block.split('"',1)[0]
        if key in ('purgeCache','purgeModels','rewrite','optimize'):
            continue
        item={}
        for name in ('label','type','min','max','step','default','options'):
            m=re.search(r'\b'+name+r':\s*("[^"]*"|\[[^\]]*\]|-?[\d.]+)',block)
            if m:
                item[name]=json.loads(m[1])
        if key=='seed':
            item.setdefault('min',-1)
            item.setdefault('max',2**53-1)
        assert 'default' in item,(key,item)
        result[key]=item
    return result


def extract(text=None):
    if text is None:
        text = (ROOT/'index.html').read_text('utf-8')
    result = {}
    builtins = [('qwen','qwen-image-21','479'), ('moss','moss-t2i','49'),
                            ('h3','minimax-h3-wenwu','364'),
                            ('inpaint','qwen-inpaint-21','370'), ('remove','qwen-remove-21','38'),
                            ('outpaint','qwen-outpaint-21','331'), ('seedvr2','seedvr2-upscale','65'),
                            ('relayvsr','h3-relayvsr','106')]
    ids=re.findall(r'^    id: "([a-zA-Z0-9_-]+)"',text,re.M)
    known={n for _,n,_ in builtins}|{'volcengine-seedream','volcengine-seedance','tela-h3','h3-swap'}
    extra=[(n,n,None) for n in ids if n not in known]
    for key,name,root in builtins+extra:
        preset = text.split('id: "'+name+'"',1)[1]
        preset=re.split(r'^    id: "',preset,maxsplit=1,flags=re.M)[0]
        if key in result or key.startswith('_') or 'workflowJson:' not in preset:
            raise ValueError('Missing or duplicate ComfyUI workflow: '+name)
        raw = preset.split('workflowJson:',1)[1].strip()
        graph = json.loads(raw.split(chr(96))[1] if raw.startswith(chr(96)) else ast.literal_eval(raw.splitlines()[0].strip().rstrip(',')))
        fields = re.split(r'\n    \]|\n  \}',preset.split('params: [',1)[-1],maxsplit=1)[0] if 'params: [' in preset else ''
        if root is None:
            outputs=[k for k,v in graph.items() if v['class_type'] in ('SaveImage','SaveVideo','VHS_VideoCombine')]
            sources=[k for k,v in graph.items() if v['class_type'] in ('LoadImage','LoadImageGoohai','LoadVideo')]
            if len(outputs)!=1 or len(sources)>1 or any(v['class_type'] in ('LoadAudio','VHS_LoadVideo') for v in graph.values()):
                raise ValueError('Define a dedicated pool adapter for '+name)
            root=outputs[0]
            video=graph[root]['class_type']!='SaveImage'
            graph[root]['inputs'].pop('videopreview',None)
            prompts=re.findall(r'node:\s*"(\d+)",\s*input:\s*"([^"]+)"',preset.split('promptTargets:',1)[-1].split(']',1)[0]) if 'promptTargets:' in preset else []
            source=sources[0] if sources else None
            media=('video' if graph[source]['class_type']=='LoadVideo' else 'image') if source else ''
            if not source and not prompts:
                raise ValueError('No supported input for '+name)
            if source:
                graph[source]['inputs']['file' if media=='video' else 'image']=''
            for nid,slot in prompts:
                graph[nid]['inputs'][slot]=''
            label=re.search(r'\bname:\s*"([^"]+)"',preset)
            result.setdefault('_extra',{})[key]=dict(output=root,video=video,source=source,media=media,
                prompts=prompts,name=label[1] if label else key)
        result.setdefault('_params',{})[key] = dict(id=name,schema=schema(fields),fields={
            k:[node,field] for k,node,field in re.findall(r'key: "([^"]+)".*?node: "(\d+)", input: "([^"]+)"', fields)
            if k not in ('purgeCache','purgeModels','rewrite','optimize','combatSpeed')})
        def inputs(node):
            return graph[node]['inputs']
        # No prompt rewriting, stored input files, preview paths or global VRAM cleanup.
        if key == 'qwen':
            inputs('493')['prompt'] = ''
            inputs(root)['images'] = ['481',0]
        elif key == 'moss':
            inputs('1')['text'] = ''
            inputs(root)['images'] = ['4',0]
            result['_base']={k:dict(class_type=graph[k]['class_type'],inputs=inputs(k)) for k in ('98','99')}
        elif key=='inpaint':
            inputs('369')['image']=''
            inputs('255').pop('image_02',None)
            inputs('255')['prompt']=''
        elif key=='remove':
            inputs('193')['image']=''
            inputs(root)['images']=['212',0]
        elif key=='h3':
            # H3 reads the provider's own desktop template at submission time.
            continue
        inputs(root)['filename_prefix'] = 'CanvasPool'
        nodes = result[key] = {}
        def visit(node):
            if node in nodes:
                return
            nodes[node] = dict(class_type=graph[node]['class_type'], inputs=inputs(node))
            for v in inputs(node).values():
                if isinstance(v,list) and len(v)==2 and isinstance(v[0],str):
                    visit(v[0])
        visit(root)
        if key in result.get('_extra',{}):
            info=result['_extra'][key]
            targets=[n for n,_ in info['prompts']]+([info['source']] if info['source'] else [])
            if any(n not in nodes for n in targets) or any('PurgeVRAM' in n['class_type'] for n in nodes.values()):
                raise ValueError('Check pool node path for '+name)
            meta=result['_params'][key]
            if set(meta['fields'])!=set(meta['schema']) or any(n not in nodes for n,_ in meta['fields'].values()):
                raise ValueError('Check parameter bindings for '+name)
    return json.dumps(result,ensure_ascii=False,indent=2)+'\n'


if __name__ == '__main__':
    import sys
    (Path(sys.argv[1]) if len(sys.argv)>1 else OUTPUT).write_text(extract(),'utf-8',newline='\n')

