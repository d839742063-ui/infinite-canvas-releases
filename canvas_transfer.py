"""Cancellable, bounded transfers from a canvas host to ComfyUI input storage.

Only input files are retried. The generation request remains with the caller.
"""

import hashlib
import http.client
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import select
import socket
import ssl
import threading
import time
from urllib import error, parse, request


_SKIP = {
    "accept-encoding", "connection", "content-length", "content-type", "cookie",
    "expect", "forwarded", "host", "keep-alive", "origin", "referer", "te",
    "trailer", "transfer-encoding", "upgrade", "x-comfy-base",
}
_RETRY = {408, 425, 429, 500, 502, 503, 504}
_BLOCK = 64 * 1024


class _Cancelled(Exception):
    pass


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _headers(raw):
    if not isinstance(raw, dict):
        raise ValueError("ComfyUI 请求头无效")
    out = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+.^_|~-]+", name):
            raise ValueError("ComfyUI 请求头名称无效")
        key = name.lower()
        if key in _SKIP or key.startswith(("proxy-", "tailscale-", "x-forwarded-", "x-canvas-", "sec-")):
            continue
        if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value) or not value.isascii():
            raise ValueError("ComfyUI 请求头内容无效")
        out[key] = value
    return out


def _filename(original, mime, digest):
    # Names chosen by a user may collide. ComfyUI may also append " (1)" on
    # conflicts, so always consume the name actually returned by /upload/image.
    ext = Path(original).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext) or ext in (".bin", ".image", ".video", ".audio"):
        ext = mimetypes.guess_extension(mime) or ".bin"
    tag = re.search(r"(__ghm-[a-zA-Z0-9_-]{1,80})\.[a-zA-Z0-9]+$", original)
    return "canvas_" + digest + (tag[1] if tag else "") + ext


def _checked_result(data, subfolder):
    if not isinstance(data, dict):
        raise ValueError("invalid response")
    name = data.get("name")
    if (not isinstance(name, str) or not name.strip() or name in (".", "..") or
            len(name) > 255 or re.search(r"[\x00-\x1f\\/:]", name) or
            data.get("subfolder", "") != subfolder or data.get("type", "input") != "input"):
        raise ValueError("invalid upload result")
    return {"name": name, "subfolder": subfolder, "type": "input"}


def _dial(ips, port, timeout):
    """Use the exact addresses approved by the shared host, without a second lookup."""
    deadline = time.monotonic() + timeout
    last = None
    for ip in ips:
        sock = socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(max(.1, deadline - time.monotonic()))
            sock.connect((str(ip), port))
            return sock
        except OSError as exc:
            last = exc
            sock.close()
            if time.monotonic() > deadline:
                break
    raise last or OSError()


class _Job:
    def __init__(self, owner, total):
        self.owner = owner
        self.info = dict(id=secrets.token_hex(16), state="running", loaded=0, total=total,
                         message="正在校验素材…", attempt=1, cached=False)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sock = None
        self.finished = None

    def snapshot(self):
        with self.lock:
            return dict(self.info)

    def check(self):
        if self.stop.is_set():
            raise _Cancelled()

    def update(self, **changes):
        with self.lock:
            self.check()
            self.info.update(changes)

    def finish(self, **changes):
        with self.lock:
            if self.stop.is_set():
                changes = {"state": "cancelled", "message": "已取消上传"}
            self.info.update(changes)
            self.finished = time.monotonic()
            self.sock = None

    def cancel(self):
        with self.lock:
            if self.finished is None:
                self.stop.set()
                self.info.update(state="cancelled", message="已取消上传")
                if self.sock is not None:
                    try:
                        self.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            return dict(self.info)


def _target(base, headers, ips, query):
    try:
        base = base.rstrip("/")
        url = parse.urlsplit(base)
        if (url.hostname not in ("127.0.0.1", "::1", "localhost") or url.scheme not in ("http", "https") or url.port == 0 or
                url.username is not None or "?" in base or "#" in base or
                not re.fullmatch(r"[\x21-\x7e]+", base) or "\\" in base or
                not re.fullmatch(r"[\x21-\x7e]*", query) or "#" in query):
            raise ValueError()
        if ips is not None:
            ips = tuple(ipaddress.ip_address(ip) for ip in ips)
            if not ips or not all(ip.is_loopback for ip in ips):
                raise ValueError()
    except (AttributeError, TypeError, ValueError):
        raise ValueError("ComfyUI 地址或参数无效") from None
    return base, _headers(headers), ips, query.lstrip("?")


class _Endpoint:
    def __init__(self, job, target, idle_timeout):
        base, headers, ips, query = target
        self.base, self.headers, self.query, self.job = base, headers, query, job
        self.idle_timeout = idle_timeout
        def factory(cls):
            def create(hostname, **kwargs):
                conn = cls(hostname, **kwargs)
                if ips is not None:
                    conn._create_connection = lambda dest, timeout, *_: _dial(ips, dest[1], timeout)
                connect = conn.connect
                response = conn.getresponse

                def open_socket():
                    job.check()
                    connect()  # HTTPS verifies the original host even with pinned IPs.
                    with job.lock:
                        job.sock = conn.sock
                        job.check()
                        conn.sock.settimeout(self.timeout)

                def await_response():
                    # On Windows shutdown() alone won't wake a blocked recv().
                    # Poll while ComfyUI is preparing its acknowledgement.
                    deadline = time.monotonic() + self.timeout
                    while True:
                        job.check()
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError()
                        if isinstance(conn.sock, ssl.SSLSocket) and conn.sock.pending():
                            break
                        if select.select([conn.sock], [], [], min(.2, remaining))[0]:
                            break
                    job.check()
                    return response()

                conn.connect = open_socket
                conn.getresponse = await_response
                return conn
            return create

        class HTTP(request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(factory(http.client.HTTPConnection), req)

        class HTTPS(request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(factory(http.client.HTTPSConnection), req, context=self._context)

        self.opener = request.build_opener(request.ProxyHandler({}),
                                           _NoRedirect(), HTTP(), HTTPS())

    def send(self, method, route, data=None, headers=None, timeout=None):
        self.job.check()
        if not route.startswith("/") or route.startswith("//"):
            raise ValueError("relative route required")
        uri = self.base + route
        if self.query:
            uri += ("&" if "?" in route else "?") + self.query
        headers = {**self.headers, **(headers or {})}
        # Keep the timeout an *idle* timeout on slow links. A one-MiB receiver
        # chunk can easily take longer than 45 s over a busy relay.
        if isinstance(data, bytes) and len(data) > _BLOCK:
            headers["Content-Length"] = str(len(data))
            data = self._parts(data, int(headers.get("X-Canvas-Offset", 0)))
        req = request.Request(uri, data=data, method=method, headers=headers)
        self.timeout = timeout or self.idle_timeout
        return self.opener.open(req, timeout=min(self.timeout, 10))

    def _parts(self, data, offset):
        for pos in range(0, len(data), _BLOCK):
            self.job.check()
            block = data[pos:pos + _BLOCK]
            yield block
            self.job.update(loaded=offset + pos + len(block))

    def exists(self, result, size):
        args = parse.urlencode({"filename": result["name"], "subfolder": result["subfolder"], "type": "input"})
        route = "/view?" + args
        try:
            try:
                with self.send("HEAD", route, headers={"Cache-Control": "no-cache"}, timeout=6) as resp:
                    if resp.headers.get("Content-Length") is not None:
                        return resp.status == 200 and resp.headers["Content-Length"] == str(size)
            except error.HTTPError as exc:
                exc.close()
                if exc.code not in (405, 501):
                    return False
            # Some remote gateways disable HEAD. Close immediately if Range
            # was ignored, rather than reading an entire video for a check.
            headers = {"Range": "bytes=0-0", "Cache-Control": "no-cache"}
            with self.send("GET", route, headers=headers, timeout=6) as resp:
                if resp.status == 206:
                    return resp.headers.get("Content-Range") == f"bytes 0-0/{size}"
                return resp.status == 200 and resp.headers.get("Content-Length") == str(size)
        except error.HTTPError as exc:
            exc.close()
        except (OSError, http.client.HTTPException):
            pass
        return False

    def upload(self, stream, filename, mime, subfolder, digest):
        job = self.job
        total = job.info["total"]

        def progress(loaded, message="正在上传到 ComfyUI…"):
            job.update(loaded=loaded, message=message, state="running")

        stream.seek(0)
        boundary = secrets.token_hex(24)
        fields = {"type": "input"}
        if subfolder:
            fields["subfolder"] = subfolder
        prefix = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                         for k, v in fields.items())
        head = (prefix + f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{filename}"'
                f'\r\nContent-Type: {mime}\r\n\r\n').encode("ascii")
        tail = f"\r\n--{boundary}--\r\n".encode("ascii")
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary,
                   "Content-Length": str(len(head) + total + len(tail))}

        def body():
            yield head
            sent = 0
            while sent < total:
                job.check()
                block = stream.read(min(_BLOCK, total - sent))
                if not block:
                    raise ValueError("file changed during upload")
                yield block
                sent += len(block)
                progress(sent)
            yield tail
            progress(sent, "已发送，正在等待 ComfyUI 确认…")

        progress(0, "正在连接 ComfyUI…")
        with self.send("POST", "/upload/image", body(), headers) as resp:
            payload = resp.read(65536)
            if not payload or (resp.headers.get("Content-Length") and
                               len(payload) < min(int(resp.headers["Content-Length"]), 65536)):
                raise OSError("incomplete upload acknowledgement")
            return _checked_result(json.loads(payload), subfolder)


class TransferManager:
    """The caller supplies a trusted local path, never a client-supplied path."""

    def __init__(self, *, idle_timeout=35, retry_delay=1.25, cache_ttl=900):
        self.idle_timeout = idle_timeout
        self.retry_delay = retry_delay
        self.cache_ttl = cache_ttl
        self.jobs = {}
        self.cache = {}
        self.lock = threading.Lock()
        self.inflight = {}

    def start(self, owner, base, headers, path, file_name, mime, cleanup=False, *,
              ips=None, query="", subfolder=""):
        target = _target(base, headers, ips, query)
        if isinstance(mime, str):
            mime = mime.partition(";")[0].strip().lower() or "application/octet-stream"
        if (not owner or not isinstance(file_name, str) or subfolder not in ("", "clipspace") or
                not isinstance(mime, str) or not re.fullmatch(r"(?:image|audio|video)/[a-zA-Z0-9.+-]{1,60}|application/octet-stream", mime)):
            raise ValueError("素材信息无效")
        path = Path(path)
        try:
            stat = path.stat()
            if not path.is_file() or not stat.st_size:
                raise ValueError("素材文件不可用")
        except OSError:
            raise ValueError("素材文件不存在") from None
        job = _Job(owner, stat.st_size)
        worker = threading.Thread(target=self._run, args=(job, target, path, stat, file_name, mime, subfolder, cleanup),
                                  daemon=True, name="ComfyUpload")
        with self.lock:
            now = time.monotonic()
            self.jobs = {k: j for k, j in self.jobs.items() if j.finished is None or j.finished > now - 900}
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
            if sum(j.finished is None for j in self.jobs.values()) >= 12:
                raise RuntimeError("上传任务较多，请稍后再试")
            if len(self.jobs) >= 512:
                self.jobs.pop(next(k for k, j in self.jobs.items() if j.finished is not None))
            worker.start()
            self.jobs[job.info["id"]] = job
        return job.snapshot()

    def _find(self, owner, id):
        with self.lock:
            job = self.jobs.get(id)
            if job is None or job.owner != owner:
                raise KeyError("上传任务不存在")
            return job

    def status(self, owner, id):
        return self._find(owner, id).snapshot()

    def cancel(self, owner, id):
        return self._find(owner, id).cancel()

    def _run(self, job, target, path, stat, file_name, mime, subfolder, cleanup):
        outcome = dict(state="error", message="素材上传失败，请重试")
        try:
            with path.open("rb") as stream:
                if not os.path.samestat(stat, os.fstat(stream.fileno())):
                    raise OSError("file replaced before upload")
                checksum = hashlib.sha256()
                while True:
                    job.check()
                    block = stream.read(1024 * 1024)
                    if not block:
                        break
                    checksum.update(block)
                if stream.tell() != stat.st_size or os.fstat(stream.fileno()).st_mtime_ns != stat.st_mtime_ns:
                    raise OSError("file modified before upload")
                digest = checksum.hexdigest()
                name = _filename(file_name, mime, digest)
                endpoint = _Endpoint(job, target, self.idle_timeout)
                # Keep credentials out of cache entries and upload status.
                base, headers, ips, query = target
                scope = (base, sorted(headers.items()), ips, query, name, mime, subfolder)
                key = (job.owner, hashlib.sha256(repr(scope).encode()).digest())
                result, cached = self._transfer(key, job, endpoint, stream, name, mime, subfolder, digest)
                outcome = dict(state="done", result=result, cached=cached, loaded=stat.st_size,
                               message="已复用远端素材" if cached else "上传完成")
        except _Cancelled:
            pass
        except error.HTTPError as exc:
            exc.close()
            outcome["message"] = "ComfyUI 拒绝上传（HTTP %s）" % exc.code
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ssl.SSLCertVerificationError):
                outcome["message"] = "ComfyUI 证书验证失败，请检查服务地址和证书"
            elif isinstance(reason, TimeoutError):
                outcome["message"] = "素材传输超时，请检查网络后重试"
            else:
                outcome["message"] = "素材传输中断，请检查服务和网络后重试"
        except Exception:
            # Never expose exception text, as it can contain auth query fields.
            outcome["message"] = "上传未获有效确认，请检查 ComfyUI 服务后重试"
        finally:
            if cleanup:
                try:
                    if os.path.samestat(path.stat(), stat):
                        path.unlink()
                except OSError:
                    pass
            job.finish(**outcome)

    def _transfer(self, key, job, endpoint, stream, name, mime, subfolder, digest):
        while True:
            job.check()
            with self.lock:
                pending = self.inflight.get(key)
                if pending is None:
                    self.inflight[key] = threading.Event()
                    cached = self.cache.get(key)
                    break
            job.update(message="正在等待相同素材上传…")
            while not pending.wait(.2):
                job.check()
        try:
            if cached and cached[0] > time.monotonic():
                job.update(message="正在检查远端素材…")
                if endpoint.exists(cached[1], job.info["total"]):
                    return cached[1].copy(), True
            for attempt in range(1, 4):
                job.update(attempt=attempt, state="running", message="正在连接 ComfyUI…")
                try:
                    result = endpoint.upload(stream, name, mime, subfolder, digest)
                    with self.lock:
                        if len(self.cache) >= 512:
                            self.cache.pop(next(iter(self.cache)))
                        self.cache[key] = (time.monotonic() + self.cache_ttl, result.copy())
                    return result, False
                except (OSError, http.client.HTTPException) as exc:
                    if isinstance(exc, error.HTTPError):
                        exc.close()
                        if exc.code not in _RETRY:
                            raise
                    if attempt == 3 or isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError):
                        raise
                    job.update(state="retrying", message=f"传输中断，即将重试（{attempt}/2）")
                    job.stop.wait(self.retry_delay * 2 ** (attempt - 1))
        finally:
            with self.lock:
                self.inflight.pop(key).set()
