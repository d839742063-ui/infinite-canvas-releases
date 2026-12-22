"""Canvas trial edge. Python 3.11+. No file writes or HTTP content logs."""
import sys
sys.dont_write_bytecode = True
import asyncio as a
import hashlib
import hmac
import ssl
import time
from pathlib import Path

CERT = Path(r"C:\CanvasCentral\data\cert")
PAIR_HASH = "3f85c6b7ddb0f36998ba62adb39c5dea6639b492bd3677d9c655ca07b5463157"
HOST = b"124.221.78.91:8443"
ALPN = "canvas-pc-v1"
RATE = 320 * 1024
TRIAL = 0


class Edge:
    def __init__(self):
        self.waiting = {}
        self.connections = set()
        self.next_send = 0

    async def send(self, dest, data):
        when = max(time.monotonic(), self.next_send)
        self.next_send = when + len(data) / RATE
        await a.sleep(max(0, when - time.monotonic()))
        dest.write(data)
        await a.wait_for(dest.drain(), 30)

    async def copy(self, reader, writer, last):
        while True:
            try:
                data = await a.wait_for(reader.read(16384), 45)
            except TimeoutError:
                if time.monotonic() - last[0] > 180:
                    return
                continue
            if not data:
                return
            last[0] = time.monotonic()
            await self.send(writer, data)

    async def pair(self, phone, pc):
        r, w = phone
        pr, pw = pc
        last = [time.monotonic()]
        pumps = [a.create_task(self.copy(r, pw, last)), a.create_task(self.copy(pr, w, last))]
        try:
            await a.wait(pumps, return_when=a.FIRST_COMPLETED)
        finally:
            for task in pumps:
                task.cancel()
            await a.gather(*pumps, return_exceptions=True)

    async def ready(self, reader, writer):
        token = await a.wait_for(reader.readexactly(32), 6)
        if not hmac.compare_digest(hashlib.sha256(token).hexdigest(), PAIR_HASH) or len(self.waiting) >= 12:
            return
        ticket = a.get_running_loop().create_future()
        self.waiting[ticket] = (reader, writer)
        try:
            writer.write(b"R")
            await a.wait_for(a.shield(ticket), 38)
            await ticket.result().wait()
        finally:
            self.waiting.pop(ticket, None)

    async def serve(self, reader, writer):
        if len(self.connections) >= 48:
            writer.close()
            return
        self.connections.add(writer)
        try:
            if writer.get_extra_info("ssl_object").selected_alpn_protocol() == ALPN:
                await self.ready(reader, writer)
                return
            head = await a.wait_for(reader.readuntil(b"\r\n\r\n"), 12)
            if not head.startswith((b"GET /", b"HEAD /", b"POST /", b"PUT /")):
                return
            hosts = [s.split(b":",1)[1].strip() for s in head.lower().split(b"\r\n") if s.startswith(b"host:")]
            if hosts != [HOST]:
                return
            for ticket, (pr, pw) in list(self.waiting.items()):
                if ticket.done() or pr.at_eof() or pw.is_closing():
                    continue
                del self.waiting[ticket]
                done = a.Event()
                ticket.set_result(done)
                try:
                    await self.send(pw, b"H" + head)
                    await self.pair((reader, writer), (pr, pw))
                finally:
                    done.set()
                return
            writer.write(b"HTTP/1.1 503 Unavailable\r\nConnection: close\r\nCache-Control: no-store\r\nRetry-After: 3\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        except (OSError, EOFError, a.IncompleteReadError, a.LimitOverrunError, TimeoutError, ValueError):
            pass
        finally:
            self.connections.discard(writer)
            writer.close()


def tls_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT / "fullchain.pem", CERT / "privkey.pem")
    ctx.set_alpn_protocols([ALPN, "http/1.1"])
    return ctx


async def main():
    ctx = tls_context()
    edge = Edge()
    async with await a.start_server(edge.serve, "0.0.0.0", 8443, ssl=ctx,
                                   limit=32768, ssl_handshake_timeout=6,
                                   ssl_shutdown_timeout=3, reuse_address=False) as server:
        import tkinter as tk
        window = tk.Tk()
        window.title("Infinite Canvas | Private relay")
        window.geometry("415x195")
        window.resizable(False, False)
        label = tk.Label(window, font=("Segoe UI", 12), justify="left")
        label.pack(pady=18)
        stop = a.Event()
        tk.Button(window, text="Stop relay and close", command=stop.set).pack()
        window.protocol("WM_DELETE_WINDOW", stop.set)
        end = time.monotonic() + TRIAL
        while not stop.is_set() and (not TRIAL or time.monotonic() < end):
            left = int(end-time.monotonic())
            timer = "%02d:%02d left" % (left//3600,left//60%60) if TRIAL else "Online"
            label.config(text="Canvas Relay  /  TLS 8443    |    %s\nDesktop channels ready: %d\nNo disk cache    /    320 KiB/s total" %
                         (timer, len(edge.waiting)))
            window.update()
            await a.sleep(.15)
        window.destroy()
        server.close()
        for writer in list(edge.connections):
            writer.close()


if __name__ == "__main__":
    try:
        a.run(main())
    except Exception as exc:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(exc), "Canvas relay stopped", 16)
