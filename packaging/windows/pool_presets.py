"""Extract only trusted generation paths from the desktop's built-in presets."""
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'mobile' / 'pool_presets.json'


def extract():
    text = (ROOT/'index.html').read_text('utf-8')
    result = {}
    for key, name, root in [('qwen','qwen-image-21','479'), ('moss','moss-t2i','49'),
                            ('h3','minimax-h3-wenwu','364')]:
        literal = text.split('id: "'+name+'"',1)[1].split('workflowJson:',1)[1].splitlines()[0].strip().rstrip(',')
        graph = json.loads(ast.literal_eval(literal))
        def inputs(node):
            return graph[node]['inputs']
        # No prompt rewriting, stored input files, preview paths or global VRAM cleanup.
        if key == 'qwen':
            inputs('493')['prompt'] = ''
            inputs(root)['images'] = ['481',0]
        elif key == 'moss':
            inputs('1')['text'] = ''
            inputs(root)['images'] = ['4',0]
        else:
            inputs('331')['model'] = ['345',0]
            inputs(root).pop('videopreview',None)
            inputs(root)['save_metadata'] = False
            inputs('51')['image'] = ''
            for field in list(inputs('265')):
                if field.startswith('ref_') and '.' in field and field != 'ref_images.ref_image_0':
                    del inputs('265')[field]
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
    return json.dumps(result,ensure_ascii=False,indent=2)+'\n'


if __name__ == '__main__':
    OUTPUT.write_text(extract(),'utf-8',newline='\n')

