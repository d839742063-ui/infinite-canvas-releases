import http.client, json, pathlib, sys, tempfile, threading
root = pathlib.Path(sys.argv[1]).resolve() if len(sys.argv)>1 else pathlib.Path(__file__).resolve().parents[1]
sys.path[:0]=[str(root), str(root/"packaging/windows")]
import canvas_packaged_launcher as desk
from mobile.server import MobileHandler, ApiProxyError
from mobile.desktop_sharing import DesktopSharing

class Device(MobileHandler):
    relay_prefix="/d/"+"a"*24
    relay_host="canvas.test"
    def deepseek_chat(self):
        try:
            auth=self.api_authorization("DeepSeek")
            self.reply(200 if auth=="Bearer test-only-value" else 400)
        except ApiProxyError:
            self.reply(401)

with tempfile.TemporaryDirectory() as tmp, desk.ThreadingHTTPServer(("127.0.0.1",0),desk.InstalledHandler) as app:
    app.sharing=DesktopSharing(pathlib.Path(tmp))
    mobile=app.sharing.ensure_local()
    mobile.RequestHandlerClass=Device
    threading.Thread(target=app.serve_forever,daemon=True).start()
    def send(server,path,key=None):
        con=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
        if server is app:
            headers={"Origin":"http://127.0.0.1:"+str(app.server_port),"Sec-Fetch-Site":"same-origin","Content-Type":"application/json"}
            body=json.dumps(dict(initial=dict(image="moss-t2i",video="test",params={}),key=key))
        else:
            path=Device.relay_prefix+path
            headers={"Host":"canvas.test","Origin":"https://canvas.test","X-Canvas-Device-Key":"1"}
            body="{}" if path.endswith("/chat") else None
        con.request("POST" if body else "GET",path,body,headers)
        response=con.getresponse()
        data=response.read()
        assert b"test-only-value" not in data
        con.close()
        return response.status,data
    try:
        assert send(app,"/_canvas/device-defaults","test-only-value")[0]==200
        assert b"moss-t2i" in send(mobile,"/")[1]
        assert json.loads(send(mobile,"/_shared/status")[1])["deviceDeepSeek"]
        assert send(mobile,"/deepseek/chat")[0]==200
        assert send(app,"/_canvas/device-defaults","")[0]==200
        assert send(mobile,"/deepseek/chat")[0]==401
        print("PASS mobile defaults, server-only credential, revocation")
    finally:
        app.shutdown()
        app.sharing.close()
