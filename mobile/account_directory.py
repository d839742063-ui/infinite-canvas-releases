"""Find the existing HTTPS account entry by username."""

import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from .accounts import AccountError, TOKEN, USERNAME, device_call, fingerprint, origin_for


DIRECTORY_API = {"/account/directory/find", "/account/directory/register", "/account/directory/proof"}


def directory_origin():
    try:
        settings = json.loads(Path(__file__).with_name("account-directory.json").read_text(encoding="utf-8-sig"))
        return origin_for(settings.get("url")) if isinstance(settings, dict) else ""
    except (OSError, ValueError, AccountError):
        return ""


def account_name(value):
    if not isinstance(value, str) or not USERNAME.fullmatch(value.strip()):
        raise AccountError("请输入有效的画布账号。")
    return value.strip().lower()


def proof_for(key, username, origin, nonce):
    return hmac.new(key.encode(), f"{username}\n{origin}\n{nonce}".encode(), hashlib.sha256).hexdigest()


class AccountDirectory:
    def __init__(self, directory):
        self.path = directory / "account-directory.sqlite3"
        self.registrations = threading.BoundedSemaphore(4)

    def query(self, sql, parameters=()):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=3)
        try:
            with connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS directory
                    (username TEXT PRIMARY KEY, origin TEXT NOT NULL, verifier TEXT NOT NULL)""")
                return connection.execute(sql, parameters).fetchone()
        finally:
            connection.close()

    def find(self, data):
        username = account_name(data.get("username"))
        found = self.query("SELECT origin FROM directory WHERE username=?", (username,))
        if not found:
            raise AccountError("账号尚未加入统一登录。请在账号所在的电脑更新画布并开启公网共享。", 404)
        return {"origin": found[0]}

    def register(self, data, key):
        username, origin, nonce = account_name(data.get("username")), origin_for(data.get("origin")), data.get("nonce")
        if not TOKEN.fullmatch(key) or not isinstance(nonce, str) or not TOKEN.fullmatch(nonce):
            raise AccountError("账号登记凭证无效。", 403)
        verifier = fingerprint(key)
        record = self.query("SELECT origin, verifier FROM directory WHERE username=?", (username,))
        if record:
            if not hmac.compare_digest(record[1], verifier):
                raise AccountError("这个账号名已在统一入口登记。", 409)
            if record[0] == origin:
                return {"ok": True}
        if not self.registrations.acquire(blocking=False):
            raise AccountError("账号入口繁忙，请稍后重试。", 429)
        try:
            response = device_call(origin, "/account/directory/proof", {"username": username, "nonce": nonce})
        finally:
            self.registrations.release()
        proof = response.get("proof")
        if not isinstance(proof, str) or not hmac.compare_digest(proof, proof_for(key, username, origin, nonce)):
            raise AccountError("无法验证账号所在的电脑。", 403)
        updated = self.query("""INSERT INTO directory VALUES (?, ?, ?) ON CONFLICT(username)
            DO UPDATE SET origin=excluded.origin WHERE directory.verifier=excluded.verifier RETURNING origin""",
                             (username, origin, verifier))
        if not updated:
            raise AccountError("这个账号名已在统一入口登记。", 409)
        return {"ok": True}


class DirectoryEnrollment:
    def __init__(self, accounts, directory_base):
        self.accounts = accounts
        self.directory_base = directory_base
        self.lock = threading.Lock()
        self.pending = None
        self.published = ()
        self.message = ""

    def proof(self, data):
        with self.lock:
            pending = self.pending
        username = account_name(data.get("username"))
        if (not pending or username != pending[0] or data.get("nonce") != pending[2] or
                self.accounts.origin != pending[1] or pending[4] <= time.monotonic()):
            raise AccountError("账号登记验证已失效。", 403)
        return {"proof": proof_for(pending[3], username, pending[1], pending[2])}

    def publish(self):
        origin = self.accounts.origin
        if not self.directory_base or not origin:
            return
        owner = self.accounts.owner()
        if not owner:
            return
        username = account_name(owner["username"])
        with self.lock:
            if self.pending or self.published == (username, origin):
                return
            with self.accounts.lock, self.accounts.database() as database:
                database.execute("CREATE TABLE IF NOT EXISTS directory_key (id INTEGER PRIMARY KEY CHECK(id=1), secret TEXT)")
                database.execute("INSERT OR IGNORE INTO directory_key VALUES (1, ?)", (secrets.token_urlsafe(32),))
                key = database.execute("SELECT secret FROM directory_key WHERE id=1").fetchone()[0]
            nonce = secrets.token_urlsafe(32)
            self.pending = (username, origin, nonce, key, time.monotonic() + 30)
        try:
            device_call(self.directory_base, "/account/directory/register",
                        {"username": username, "origin": origin, "nonce": nonce}, key)
        except AccountError as error:
            self.message = "这个账号名已登记，请联系统一账号入口的管理员。" if error.status == 409 else "暂未加入统一登录，画布会自动重试。"
        else:
            with self.lock:
                self.published = (username, origin)
                self.message = "已加入统一登录"
        finally:
            with self.lock:
                self.pending = None
