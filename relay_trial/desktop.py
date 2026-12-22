"""Adapter for the installed desktop canvas. Only talks to its public mobile route."""
import asyncio as a
import hashlib
import http.client
import json
import os
import collections
import re
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ["LOCALAPPDATA"])/"InfiniteCanvas"/"Relay"
TRIAL = 0
attempts = collections.deque(maxlen=12)
EDGE = "124.221.78.91"
PORT = 8443
HOST = f"{EDGE}:{PORT}"
PIN = "ea708d5ea9bb245991cd0c65192916069f752e76c2b33b5b5acadc5b87e19971"
APP = 8125
ALPN = "canvas-pc-v1"
ALLOW = set("cookie content-type content-length if-none-match range if-range sec-fetch-site "
            "x-canvas-client x-canvas-kind x-canvas-name x-canvas-upload x-canvas-file x-canvas-transfer "
            "x-comfy-base sec-websocket-key sec-websocket-version sec-websocket-protocol".split())


def current_host():
    for port in (8124, 8123):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/_canvas/status")
            if json.loads(conn.getresponse().read(2048)).get("application") != "infinite-canvas-packaged-v1":
                continue
            conn.request("GET", "/_canvas/share")
            share = json.loads(conn.getresponse().read(32768))
            public = share.get("public") or {}
            url = urlsplit(public.get("url", ""))
            if (share.get("localReady") and public.get("enabled") and url.scheme == "https"
                    and re.fullmatch(r"[a-z0-9.-]+\.ts\.net(?::(?:8443|10000))?", url.netloc)):
                return url.netloc
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()


def request(head, host):
    # One strictly framed request per connection. Never pass through loopback
    # Host, forwarded identity headers, client specified proxy targets or pipelining.
    lines = head[:-4].decode("ascii").split("\r\n")
    method, path, protocol = lines[0].split(" ")
    if (method not in ("HEAD", "GET", "PUT", "POST") or protocol != "HTTP/1.1"
            or not re.fullmatch(r"/[!-~]*", path) or path.startswith(("//", "/_canvas", "/_account"))
            or "\\" in path or "#" in path):
        raise ValueError()
    headers = {}
    for line in lines[1:]:
        name, value = line.split(":", 1)
        name = name.lower()
        if (not re.fullmatch("[a-z0-9-]+", name) or name in headers
                or not re.fullmatch("[ -~]*", value) or name in ("expect", "transfer-encoding")):
            raise ValueError()
        headers[name] = value.strip()
    if headers.get("host") != HOST or headers.get("origin", "https://"+HOST) != "https://"+HOST:
        raise ValueError()
    if method in ("PUT","POST") and "origin" not in headers:
        raise ValueError()
    size = headers.get("content-length", "0")
    if not re.fullmatch("[0-9]{1,10}",size) or int(size)>512*1024*1024 or (method in ("GET","HEAD") and int(size)):
        raise ValueError()
    ws = method == "GET" and path.split("?")[0] == "/comfy/ws" and headers.get("upgrade","").lower()=="websocket"
    out = [f"{method} /_canvas_funnel{path} HTTP/1.1", f"Host: {host}",
           f"X-Forwarded-Host: {host}", "X-Forwarded-Proto: https"]
    if "origin" in headers:
        out.append(f"Origin: https://{host}")
    out.extend(f"{key}: {val}" for key,val in headers.items() if key in ALLOW)
    out.extend(["Connection: Upgrade", "Upgrade: websocket"] if ws else ["Connection: close"])
    return ("\r\n".join(out)+"\r\n\r\n").encode(), int(size), ws


async def pump(reader, writer, count=None):
    while count is None or count > 0:
        chunk = await reader.read(min(count or 65536, 65536))
        if not chunk:
            if count:
                raise EOFError()
            return
        writer.write(chunk)
        await writer.drain()
        if count is not None:
            count -= len(chunk)


async def handle(reader, writer, host):
    try:
        head = await a.wait_for(reader.readuntil(b"\r\n\r\n"), 12)
        packet, count, ws = request(head,host)
    except (ValueError, a.LimitOverrunError):
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        return
    if packet.startswith(b"POST /_canvas_funnel/_shared/sign-in"):
        now = time.monotonic()
        if len(attempts) == 12 and now-attempts[0] < 60:
            writer.write(b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 60\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        attempts.append(now)
    source, sink = await a.open_connection("127.0.0.1", APP)
    tasks = []
    try:
        sink.write(packet)
        await sink.drain()
        if count:
            await pump(reader, sink, count)
        response = await source.readuntil(b"\r\n\r\n")
        writer.write(response)
        await writer.drain()
        if ws and response.split(b" ",2)[1] == b"101":
            tasks = [a.create_task(pump(reader,sink)),a.create_task(pump(source,writer))]
            await a.wait(tasks,return_when=a.FIRST_COMPLETED)
        else:
            await pump(source,writer)
    finally:
        for t in tasks:
            t.cancel()
        sink.close()
        await a.gather(*tasks,return_exceptions=True)


def context():
    ctx = ssl.create_default_context(cafile=str(HERE/"root-ca.crt"))
    ctx.set_alpn_protocols([ALPN])
    return ctx


async def worker(ctx, token, host, offset=0):
    # Stagger idle renewals so all ten channels never expire together.
    await a.sleep(offset)
    delay = 1
    while True:
        writer = None
        try:
            reader, writer = await a.wait_for(a.open_connection(EDGE, PORT, ssl=ctx),10)
            tls = writer.get_extra_info("ssl_object")
            if tls.selected_alpn_protocol()!=ALPN or hashlib.sha256(tls.getpeercert(True)).hexdigest()!=PIN:
                raise ValueError()
            writer.write(token)
            await writer.drain()
            if await a.wait_for(reader.readexactly(1),8)!=b"R":
                raise ValueError()
            delay = 1
            if await a.wait_for(reader.read(1),48)==b"H":
                await handle(reader,writer,host)
        except (OSError, EOFError, ValueError, TimeoutError,a.IncompleteReadError,a.LimitOverrunError):
            delay = min(delay*2,30)
        finally:
            if writer:
                writer.close()
        if delay > 1:
            await a.sleep(delay)


def still_on(host):
    conn=http.client.HTTPConnection("127.0.0.1",APP,timeout=3)
    try:
        conn.request("HEAD","/_canvas_funnel/",headers={
            "Host":host,"X-Forwarded-Host":host,"X-Forwarded-Proto":"https"})
        return conn.getresponse().status==200
    except (OSError,http.client.HTTPException):
        return False
    finally:
        conn.close()


async def main():
    token = (STATE/"pair.bin").read_bytes()
    ctx = context()
    end = time.monotonic()+TRIAL if TRIAL else float("inf")
    def active():
        return time.monotonic()<end and not (STATE/"stop").exists()
    while active():
        host = await a.to_thread(current_host)
        if not host:
            await a.sleep(10)
            continue
        tasks = [a.create_task(worker(ctx,token,host,i*.38)) for i in range(10)]
        try:
            while active() and await a.to_thread(still_on,host):
                await a.sleep(4)
        finally:
            for t in tasks:
                t.cancel()
            await a.gather(*tasks,return_exceptions=True)
        await a.sleep(2)


if __name__ == "__main__":
    import msvcrt
    import sys
    if "--stop" in sys.argv:
        (STATE/"stop").touch()
        raise SystemExit()
    if "--start" in sys.argv:
        (STATE/"stop").unlink(missing_ok=True)
    with (STATE/"active.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            raise SystemExit("Already running")
        else:
            a.run(main())
