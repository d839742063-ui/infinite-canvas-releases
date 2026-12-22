"""Isolated desktop UI and MCP subprocess smoke test on Windows."""
import os
import tempfile
from test_canvas_pool import *
sys.path.insert(0,str(ROOT/'packaging/windows'))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['LOCALAPPDATA']=tmp
        import canvas_packaged_launcher as desk
        from urllib.request import build_opener,ProxyHandler,Request
        s=desk.InstalledServer(('127.0.0.1',0),desk.InstalledHandler)
        s.sharing.relay.pool=pool.Pool(s.sharing.relay,Path(tmp)/'files')
        s.sharing.relay.pool.start(s.server_port)
        base=f'http://127.0.0.1:{s.server_port}'
        threading.Thread(target=s.serve_forever,daemon=True).start()
        api=fake()
        m=None
        try:
            subprocess.run(['node',str(ROOT/'tests/pool_ui.cjs'),base,api.url],check=True)
            runtime=sys.argv[1] if len(sys.argv)>1 else sys.executable
            command=[runtime,'-I','-B',str(ROOT/'mobile'/'canvas_mcp.py')]
            if '--verify-miaobot' in sys.argv:
                with build_opener(ProxyHandler({})).open('http://127.0.0.1:8799/api/mcp/servers',timeout=4) as r:
                    entry=next(v for v in json.load(r)['servers'] if v['name']=='canvas-pool')
                assert entry['enabled'] is True and [entry['command'],*entry['args']]==command
                print('PASS live MiaoBot registration matches the tested executable and arguments')
            m=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE)
            m.stdin.write(b'{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}\n')
            m.stdin.flush()
            assert json.loads(m.stdout.readline())['result']['serverInfo']['name']=='canvas-pool'
            def tool(name,**kwargs):
                m.stdin.write(json.dumps(dict(id=1,method='tools/call',params=dict(name=name,arguments=kwargs))).encode()+b'\n')
                m.stdin.flush()
                result=json.loads(m.stdout.readline())['result']
                assert not result['isError'],result
                return json.loads(result['content'][0]['text'])
            assert tool('list_devices')['devices'][0]['status']=='idle'
            assert tool('list_jobs')==[]
            for kind in ['image','video']:
                j=tool('generate_'+kind,prompt='test 原件回传')[0]
                for i in range(25):
                    row=tool('job_status',job_id=j['job_id'])
                    if row['state']=='completed':
                        break
                    time.sleep(.25)
                assert row['state']=='completed',row
                assert Path(tool('get_result',job_id=j['job_id'])['result']).is_file()
                req=Request(base+'/_canvas/share',json.dumps(dict(action='pool-result',job=j['job_id'])).encode(),
                            {'Origin':base,'Sec-Fetch-Site':'same-origin','Content-Type':'application/json'})
                with build_opener(ProxyHandler({})).open(req) as r:
                    assert r.read()==(IMG if kind=='image' else VIDEO)
            p=pool.Pool(s.sharing.relay,Path(tmp)/'files')
            assert len(p.tool('list_jobs',{}))==2
            print('PASS embedded runtime MCP -> desktop -> Comfy -> original file -> persisted jobs')
        finally:
            if m:
                m.stdin.close()
                m.wait(4)
            s.shutdown()
            s.server_close()
            api.shutdown()
            api.server_close()

if __name__=='__main__':
    main()

