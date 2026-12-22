"""Infinite Canvas 2.3 - headless host and local operator panel."""
import asyncio as a
import hashlib, os, runpy, secrets, sys, time
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
APP = HERE / "CanvasHub.pyw"
DB = HERE / "CanvasDevices.sqlite3"
CHECK = HERE / "CanvasCheck.txt"
OFFER = HERE / "CanvasInvite.sha256"
TASK = HERE / "CanvasHubAuto.xml"
EXPECTED = "2b60253af986dedb9bbf4041c67ebc5f145d8f441aa073f21b42e2aa5638d216"


def load():
    if hashlib.sha256(APP.read_bytes()).hexdigest() != EXPECTED:
        raise ValueError("Check CanvasHub.pyw version")
    if not DB.is_file():
        raise ValueError("Missing CanvasDevices.sqlite3")
    return runpy.run_path(str(APP))


def task(user, exe):
    return fr"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<RegistrationInfo><Description>Infinite Canvas - device gateway on 8443</Description><URI>\CanvasHubAuto</URI></RegistrationInfo>
<Triggers><BootTrigger><Enabled>true</Enabled><Delay>PT15S</Delay></BootTrigger></Triggers>
<Principals><Principal id="Owner"><UserId>{escape(user)}</UserId><LogonType>S4U</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings>
<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
<StartWhenAvailable>true</StartWhenAvailable>
<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
<RestartOnFailure><Interval>PT1M</Interval><Count>10</Count></RestartOnFailure>
</Settings>
<Actions Context="Owner"><Exec><Command>{escape(str(exe))}</Command>
<Arguments>-I -B "{escape(str(HERE / 'CanvasStartup.pyw'))}" --serve</Arguments>
<WorkingDirectory>{escape(str(HERE))}</WorkingDirectory>
</Exec></Actions></Task>"""


def sha(code):
    return hashlib.sha256(code.encode()).hexdigest()


async def serve(api, host="0.0.0.0", port=8443):
    class Background(api["Hub"]):
        async def route(self,r,w):
            if w.get_extra_info("ssl_object").selected_alpn_protocol()!="canvas-pool-v1":
                return await super().route(r,w)
            header=await a.wait_for(r.readexactly(88),8)
            proof=hashlib.sha256(header[:64]).hexdigest()
            row=self.db.execute("SELECT id FROM devices WHERE proof=?",(proof,)).fetchone()
            dev=header[64:].decode("ascii")
            if not row or dev==row[0]:
                return
            async def frame(reader):
                h=await a.wait_for(reader.readexactly(4),20)
                n=int.from_bytes(h,"big")
                if not 0<n<=1500000:
                    raise ValueError()
                return h+await a.wait_for(reader.readexactly(n),22)
            payload=await frame(r)
            if not self.db.execute("SELECT id FROM devices WHERE proof=?",(proof,)).fetchone():
                return
            for ticket,(pr,pw) in list(self.waiting.get(dev,{}).items()):
                if ticket.done() or pr.at_eof() or pr.exception() or pw.is_closing():
                    continue
                del self.waiting[dev][ticket]
                done=a.Event()
                ticket.set_result(done)
                try:
                    await self.send(pw,b"P"+row[0].encode()+payload)
                    await self.send(w,await frame(pr))
                finally:
                    done.set()
                break

        async def credentials(self, fields, signup):
            if signup:
                fields = dict(fields, invite=sha(fields.get("invite","")))
            return await super().credentials(fields, signup)

    hub = Background(DB)
    deadline = 0
    try:
        ctx=api["tls_context"]()
        ctx.set_alpn_protocols(["canvas-pool-v1",api["ALPN"],"http/1.1"])
        async with await a.start_server(hub.serve, host, port, ssl=ctx,
                limit=32768, ssl_handshake_timeout=6, ssl_shutdown_timeout=3, reuse_address=False):
            OFFER.unlink(missing_ok=True)
            while True:
                hub.reap()
                if CHECK.exists() and CHECK.stat().st_size == 0:
                    count = sum(hub.available(d) for d in hub.waiting)
                    CHECK.write_text(f"Online   /   TLS {port}   /   PCs: {count}")
                if OFFER.exists():
                    value = OFFER.read_text().strip()
                    OFFER.unlink(missing_ok=True)
                    if len(value) == 64:
                        hub.invite = value
                        deadline = time.monotonic() + 600
                if deadline and time.monotonic() > deadline:
                    hub.invite = secrets.token_hex(32)
                    deadline = 0
                await a.sleep(.5)
    finally:
        for w in list(hub.connections):
            w.close()
        hub.db.close()


def panel():
    import tkinter as tk
    from tkinter import messagebox
    win = tk.Tk()
    win.title("Canvas Hub - Startup")
    win.geometry("460x245")
    win.withdraw()
    try:
        load()["tls_context"]()
        exe = Path(sys.executable).with_name("pythonw.exe")
        if not exe.is_file():
            raise ValueError("Missing pythonw.exe")
        account = os.environ["COMPUTERNAME"] + "\\" + os.environ["USERNAME"]
        TASK.write_text(task(account, exe), encoding="utf-16")
    except Exception as e:
        messagebox.showerror("Preflight", str(e))
        win.destroy()
        return
    win.deiconify()
    tag = sha(Path(__file__).read_text(encoding="ascii"))[:16]
    tk.Label(win, text="CanvasHubAuto.xml ready   /   " + tag).pack(pady=8)
    tk.Label(win, text=str(exe), wraplength=425).pack()
    status = tk.Label(win, text="Checking background task ...")
    status.pack(pady=10)
    code = tk.StringVar()
    def issue():
        secret = secrets.token_hex(8)
        tmp = OFFER.with_suffix(".tmp")
        tmp.write_text(sha(secret))
        tmp.replace(OFFER)
        code.set(secret)
        win.after(600000, lambda: code.set("") if code.get()==secret else None)
    btn = tk.Button(win, text="New single-use code (10 minutes)", command=issue, state="disabled")
    btn.pack()
    tk.Label(win, textvariable=code).pack()
    def probe():
        CHECK.write_text("")
        win.after(1700, report)
    def report():
        msg = CHECK.read_text()
        status.config(text=msg or "Background task not running")
        btn.config(state="normal" if msg.startswith("Online") else "disabled")
    tk.Button(win, text="Refresh status", command=probe).pack()
    probe()
    win.mainloop()


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        a.set_event_loop_policy(a.WindowsSelectorEventLoopPolicy())
        a.run(serve(load()))
    else:
        panel()

