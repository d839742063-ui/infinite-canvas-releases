"""Public account portal and the single-use handoff to a selected canvas."""

from html import escape
import json
import re
import secrets
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .account_directory import DIRECTORY_API
from .accounts import (ACCOUNT_COOKIE, CLIENT_API, DESKTOP_EXCHANGE, DEVICE_API, DEVICE_ID, EXCHANGE, LAST_DEVICE_COOKIE,
                       PORTAL, PORTAL_POST, SHARE_API, SHARE_COOKIE, AccountError, origin_for)
from .central_account import api_call as central_api, configured_origin as central_origin, LocalDevice
from pathlib import Path as _Path

DESKTOP_LOGIN_COOKIE = "__Host-canvas-desktop-login"


def central_mode():
    """本机配置为中央账号时, 进门票据向中央服务核验。"""
    try:
        cfg = json.loads(_Path(__file__).with_name("central-account.json").read_text(encoding="utf-8-sig"))
        return isinstance(cfg, dict) and cfg.get("mode") == "central"
    except (OSError, ValueError):
        return False


def central_state_dir():
    """与 launcher 一致的本地状态目录, 用于读取本机 device_key。"""
    import os
    return _Path(os.environ.get("LOCALAPPDATA") or _Path.home() / "AppData" / "Local") / "InfiniteCanvas"

STYLE = """
*{box-sizing:border-box} body{margin:0;min-height:100svh;background:#1a1a1a;color:#f2f2f2;
font:16px system-ui,sans-serif;padding:clamp(18px,8vw,70px) 16px}
main{width:min(100%,510px);margin:auto;background:#242424;border:1px solid #484848;
border-radius:20px;padding:clamp(18px,5vw,32px)}
h1{font-size:26px;margin:0 0 12px} h2{font-size:16px;margin:26px 0 10px}
p{color:#c0c0c0;line-height:1.5;margin:8px 0 18px}
form{margin:0} form.stack{display:grid;gap:10px}
input,button{border:1px solid #666;border-radius:9px;min-height:44px;padding:9px 12px;font:inherit}
input{width:100%;background:#181818;color:inherit}
button{background:#3a3a3a;color:#fff;cursor:pointer} button.primary{background:#eee;color:#171717}
button:disabled{opacity:.5;cursor:default} a{color:#ddd}
.device{display:flex;align-items:center;justify-content:space-between;gap:8px;
border-bottom:1px solid #454545;padding:10px 0;flex-wrap:wrap}
.device strong{overflow-wrap:anywhere} small{display:block;color:#b0b0b0;margin-top:3px}
.actions{display:flex;gap:6px;flex-wrap:wrap} .error{color:#ffb6a3}
output{display:block;padding:10px;background:#181818;border-radius:8px;overflow-wrap:anywhere;font-family:monospace}
.footer{margin-top:24px}
"""


def cookie_value(handler, name):
    cookies = "; ".join(handler.headers.get_all("Cookie", []))
    values = re.findall(r"(?:^|;\s*)" + re.escape(name) + r"=([A-Za-z0-9_-]{1,100})(?=;|$)", cookies)
    return values[0] if len(values) == 1 else ""


def cookie(name, value, lifetime):
    return f"{name}={value}; Max-Age={lifetime}; Path=/; Secure; HttpOnly; SameSite=Lax"


def page(handler, title, content, status=200, *, headers=None, policy="form-action 'self'"):
    body = f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · 无限画布</title><style>{STYLE}</style>
<main><h1>{escape(title)}</h1>{content}</main></html>"""
    handler.reply(status, body.encode("utf-8"), "text/html; charset=utf-8", {
        "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; {policy}",
        **(headers or {}),
    })


def login_form(handler, error=None, *, signed_out=False):
    message = f'<p class="error" role="alert">{escape(str(error))}</p>' if error else (
        '<p role="status">已退出登录。</p>' if signed_out else '<p>使用账号和密码登录后，可以访问该账号下的设备。</p>'
    )
    page(handler, "登录画布账号", f"""{message}
<form class="stack" action="/account/login" method="post">
<label for="username">账号</label><input id="username" name="username" autocomplete="username" autocapitalize="off" maxlength="32" required>
<label for="password">密码</label><input id="password" name="password" type="password" autocomplete="current-password" maxlength="128" required>
<button type="submit" class="primary">登录</button></form>""", error.status if error else 200)


def device_list(handler, session, pairing=""):
    accounts = handler.server.accounts
    username, devices = accounts.devices(session)
    received, outgoing = accounts.sharing_list(session)
    last = cookie_value(handler, LAST_DEVICE_COOKIE)
    devices.sort(key=lambda item: item[0] != last)
    rows = []
    for device, label, origin in devices:
        status = "在线" if origin else "离线"
        if device == last:
            status += " · 上次使用"
        disabled = "" if origin else " disabled"
        remove = f"""<form method="post" action="/account/remove">
<input type="hidden" name="device" value="{device}"><button type="submit">移除</button></form>""" if device != "home" else ""
        rows.append(f"""<div class="device"><div><strong>{escape(label)}</strong><small>{status}</small></div>
<div class="actions"><form method="post" action="/account/select">
<input type="hidden" name="device" value="{device}"><button class="primary" type="submit"{disabled}>进入画布</button></form>
<form method="post" action="/account/share"><input type="hidden" name="device" value="{device}">
<button type="submit">分享设备</button></form>{remove}</div></div>""")
    incoming_rows = []
    for entry in received:
        key = f"shared-{entry['id']}"
        note = " · 上次使用" if key == last else ""
        rights = "可生成" if entry["generate"] else "可编辑"
        incoming_rows.append(f"""<div class="device"><div><strong>{escape(entry["label"])}</strong>
<small>{escape(entry["sender"])} 分享 · {rights}{note}</small></div><div class="actions">
<form method="post" action="/account/select"><input type="hidden" name="device" value="{key}">
<button class="primary" type="submit">进入画布</button></form>
<form method="post" action="/account/remove"><input type="hidden" name="device" value="{key}">
<button type="submit">移除</button></form></div></div>""")
    received_section = f"<h2>别人分享给我的设备</h2>{''.join(incoming_rows)}" if incoming_rows else ""
    outgoing_rows = []
    for entry in outgoing:
        who = escape(entry["recipient_name"]) if entry["recipient_name"] else "等待接受"
        outgoing_rows.append(f"""<div class="device"><div><strong>{escape(entry["label"])}</strong><small>{who}</small></div>
<form method="post" action="/account/revoke"><input type="hidden" name="share" value="{entry['id']}">
<button type="submit">撤销</button></form></div>""")
    sent_section = f"<h2>我分享的设备</h2>{''.join(outgoing_rows)}" if outgoing_rows else ""
    code = f"<p>在另一台电脑的「共享设置 → 绑定电脑」输入此码。有效期 10 分钟，使用一次即失效。</p><output>{pairing}</output>" if pairing else ""
    open_binding = " open" if pairing else ""
    page(handler, "选择电脑", f"""<div class="device"><div><strong>{escape(username)}</strong><small>当前登录账号</small></div>
<form method="post" action="/account/logout"><button type="submit">退出登录</button></form></div>
<p><a href="/account">刷新电脑列表</a></p>
{''.join(rows)}{received_section}{sent_section}
<h2>接受设备邀请</h2><form class="stack" method="post" action="/account/accept">
<label for="invite">邀请链接</label><input id="invite" name="invite" type="url" maxlength="500" spellcheck="false" required>
<button type="submit">接受邀请</button></form>
<details class="footer"{open_binding}><summary>绑定自己的电脑</summary>{code}
<form method="post" action="/account/pair"><button type="submit">生成一次性绑定码</button></form></details>""")


def share_page(handler, session, device):
    _, devices = handler.server.accounts.devices(session)
    label = next((label for key, label, _ in devices if key == device), "")
    if not label:
        raise AccountError("请选择自己账号下的设备。", 404)
    page(handler, "分享设备", f"""<p>{escape(label)} · 对方可以查看和编辑这台电脑的共享画布。</p>
<form class="stack" method="post" action="/account/invite"><input type="hidden" name="device" value="{device}">
<label><input type="checkbox" name="generate" value="yes" checked style="width:auto;min-height:0">允许提交 ComfyUI 生成任务</label>
<button type="submit" class="primary">生成邀请链接</button></form><p class="footer"><a href="/account">返回设备列表</a></p>""")


def show_invite(handler, link):
    nonce = secrets.token_urlsafe(18)
    page(handler, "复制设备邀请", f"""<p>把链接发给对方。对方登录自己的画布账号，在「接受设备邀请」里粘贴此链接。</p>
<label for="shareLink">邀请链接</label><input id="shareLink" value="{escape(link, quote=True)}" readonly>
<button id="copyInvite" type="button" class="primary">复制链接</button><p id="copyStatus" role="status"></p>
<p>邀请有效期 24 小时，可由一个账号接受。</p><a href="/account">返回设备列表</a>
<script nonce="{nonce}">document.getElementById('copyInvite').onclick=async()=>{{
 const link=document.getElementById('shareLink'), status=document.getElementById('copyStatus');
 try {{await navigator.clipboard.writeText(link.value);status.textContent='已复制';}}
 catch (_) {{link.select();status.textContent='链接已选中，可手动复制';}}
}};</script>""", policy=f"form-action 'self'; script-src 'nonce-{nonce}'")

def handoff(handler, origin, ticket, device):
    nonce = secrets.token_urlsafe(18)
    handler.account_handoff = True
    managed = '<input type="hidden" name="managed" value="1">' if cookie_value(handler, DESKTOP_LOGIN_COOKIE) == "1" else ""
    page(handler, "正在打开画布", f"""<form id="handoff" method="post" action="{escape(origin + EXCHANGE, quote=True)}">
<input type="hidden" name="ticket" value="{ticket}">{managed}<button type="submit">继续进入</button></form>
<script nonce="{nonce}">document.getElementById('handoff').submit()</script>""",
         headers={"Set-Cookie": cookie(LAST_DEVICE_COOKIE, device, 30 * 86400)},
         policy=f"form-action {origin}; script-src 'nonce-{nonce}'")


def is_account_route(route):
    return (route in (PORTAL, EXCHANGE, DESKTOP_EXCHANGE) or route in DEVICE_API
            or route in SHARE_API or route in CLIENT_API or route in DIRECTORY_API or route in PORTAL_POST)


def form_fields(handler):
    if handler.headers.get_content_type() != "application/x-www-form-urlencoded":
        raise AccountError("无法读取登录表单。", 415)
    fields = parse_qs(handler.rfile.read(handler.body_size).decode("utf-8"), max_num_fields=4, keep_blank_values=True)
    if any(len(values) != 1 for values in fields.values()):
        raise AccountError("表单重复提交，请重新打开页面。")
    return {name: values[0] for name, values in fields.items()}


def serve_account(handler):
    accounts = handler.server.accounts
    path = handler.route
    current_origin = "https://" + handler.public_request.host
    session = cookie_value(handler, ACCOUNT_COOKIE)
    try:
        if path in DEVICE_API or path in SHARE_API or path in CLIENT_API or path in DIRECTORY_API:
            if handler.command != "POST" or handler.headers.get_all("Origin"):
                raise AccountError("无效的设备请求。", 403)
            if path not in DIRECTORY_API and not accounts.owner():
                raise AccountError("这台电脑没有提供账号入口。", 404)
            if handler.headers.get_content_type() != "application/json":
                raise AccountError("无法读取设备请求。", 415)
            data = json.loads(handler.rfile.read(handler.body_size))
            if not isinstance(data, dict):
                raise AccountError("无法读取设备请求。")
            authorization = handler.headers.get_all("Authorization", [])
            token = authorization[0].removeprefix("Bearer ") if len(authorization) == 1 and authorization[0].startswith("Bearer ") else ""
            if path in DIRECTORY_API:
                enrollment = getattr(handler.server, "directory_enrollment", None)
                if path == "/account/directory/proof" and enrollment:
                    result = enrollment.proof(data)
                elif enrollment and enrollment.directory_base == current_origin:
                    directory = handler.server.account_directory
                    result = directory.find(data) if path == "/account/directory/find" else directory.register(data, token)
                else:
                    raise AccountError("这个入口没有提供账号查询服务。", 404)
            elif path in CLIENT_API:
                result = serve_desktop_client(handler, data, token)
            elif path == "/account/shared/claim":
                result = accounts.claim_invite(data, token)
            elif path == "/account/shared/enter":
                result = accounts.enter_share(data, token)
            else:
                result = accounts.device_request(path, data, token)
            if result is None:
                handler.reply(204)
            else:
                handler.reply(200, json.dumps(result).encode("utf-8"))
            return
        if path in (EXCHANGE, DESKTOP_EXCHANGE):
            if handler.command != "POST":
                raise AccountError("请从账号入口选择这台电脑。", 403)
            fields = form_fields(handler)
            desktop = path == DESKTOP_EXCHANGE
            origins = [fields.get("portal", "")] if desktop else handler.headers.get_all("Origin", [])
            if len(origins) != 1 or origin_for(origins[0]) != origins[0]:
                raise AccountError("请从账号入口选择这台电脑。", 403)
            ticket = fields.get("ticket", "")
            # 中央账号: 向中央服务核验一次性进门票据, 成功后建中央会话
            if central_mode():
                key = LocalDevice(central_state_dir()).load()[0]
                if key:
                    try:
                        central_api(central_origin(), "/api/tickets/verify",
                                    {"ticket": ticket, "device_key": key})
                        grant = {"portal": origins[0], "central": True, "generate": True}
                        handler.enter_canvas("Lax", grant, managed=desktop)
                        return
                    except AccountError:
                        pass  # 票据无效则继续走原有流程给出标准错误
            grant = accounts.connect(ticket, current_origin, origins[0], desktop=desktop)
            handler.enter_canvas("Lax", grant, managed=desktop or fields.get("managed") == "1")
            return
        if not accounts.owner():
            raise AccountError("请先在桌面端创建画布账号。", 404)
        if path == PORTAL and handler.command in ("GET", "HEAD"):
            if handler.command == "GET" and urlsplit(handler.path).query == "desktop=1":
                handler.reply(303, headers={"Location": PORTAL, "Set-Cookie": cookie(DESKTOP_LOGIN_COOKIE, "1", 12 * 3600)})
                return
            if accounts.authenticated(session):
                device_list(handler, session)
            else:
                login_form(handler, signed_out=urlsplit(handler.path).query == "signedOut=1")
            return
        if handler.command != "POST" or handler.headers.get_all("Origin") != [current_origin]:
            raise AccountError("请从画布账号页面操作。", 403)
        if path == "/account/login":
            fields = form_fields(handler)
            client = handler.headers.get("X-Forwarded-For", "")[:128] or handler.client_address[0]
            authenticated = accounts.login(fields.get("username", ""), fields.get("password", ""), client)
            handler.reply(303, headers={"Location": PORTAL, "Set-Cookie": cookie(ACCOUNT_COOKIE, authenticated, 12 * 3600)})
            return
        fields = form_fields(handler)
        if path == "/account/logout":
            identity = accounts.logout(session)
            if identity:
                handler.server.revoke_sessions(identity)
            handler.reply(303, headers={
                "Location": PORTAL + "?signedOut=1",
                "Set-Cookie": (cookie(ACCOUNT_COOKIE, "", 0), cookie(SHARE_COOKIE, "", 0)),
            })
            return
        accounts.require_session(session)
        if path == "/account/pair":
            device_list(handler, session, accounts.make_pairing(session))
        elif path in ("/account/select", "/account/share", "/account/invite", "/account/remove"):
            device = fields.get("device", "")
            shared = device.startswith("shared-") and DEVICE_ID.fullmatch(device.removeprefix("shared-"))
            if device != "home" and not DEVICE_ID.fullmatch(device) and not shared:
                raise AccountError("请选择电脑。")
            if path == "/account/select":
                origin, ticket = accounts.select(session, device)
                handoff(handler, origin, ticket, device)
            elif path == "/account/share":
                share_page(handler, session, device)
            elif path == "/account/invite":
                show_invite(handler, accounts.make_invite(session, device, fields.get("generate") == "yes"))
            elif device != "home":
                accounts.remove(session, device)
                handler.reply(303, headers={"Location": PORTAL})
            else:
                raise AccountError("请选择可以移除的电脑。")
        elif path == "/account/accept":
            accounts.accept_invite(session, fields.get("invite", ""))
            handler.reply(303, headers={"Location": PORTAL})
        elif path == "/account/revoke":
            share = fields.get("share", "")
            if not DEVICE_ID.fullmatch(share):
                raise AccountError("请选择要撤销的设备分享。")
            accounts.revoke(session, share)
            handler.server.revoke_sessions(share, guest=True)
            handler.reply(303, headers={"Location": PORTAL})
        else:
            handler.reply(404)
    except ValueError:
        show_error(handler, AccountError("无法读取请求。"), accounts)
    except AccountError as error:
        show_error(handler, error, accounts)
    except (OSError, sqlite3.Error):
        handler.close_connection = True
        handler.reply(503, b'{"error":"Account storage unavailable"}')


def serve_desktop_client(handler, data, token):
    accounts = handler.server.accounts
    path = handler.route
    if path == "/account/client/login":
        username, password = data.get("username"), data.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            raise AccountError("请输入账号和密码。", 401)
        client = handler.headers.get("X-Forwarded-For", "")[:128] or handler.client_address[0]
        token = accounts.login(username, password, client)
    elif path == "/account/client/logout":
        identity = accounts.logout(token)
        if identity:
            handler.server.revoke_sessions(identity)
        return None
    else:
        accounts.require_session(token)
    if path == "/account/client/select":
        device = data.get("device")
        if not isinstance(device, str) or not (
            device == "home" or DEVICE_ID.fullmatch(device) or
            (device.startswith("shared-") and DEVICE_ID.fullmatch(device.removeprefix("shared-")))
        ):
            raise AccountError("请选择一台设备。")
        origin, ticket = accounts.select(token, device, desktop=True)
        return {"origin": origin, "ticket": ticket}
    username, owned = accounts.devices(token)
    received, _ = accounts.sharing_list(token)
    devices = [{"id": key, "name": label, "online": bool(origin)} for key, label, origin in owned]
    devices.extend({"id": "shared-" + row["id"], "name": row["label"], "online": True, "sharedBy": row["sender"]}
                   for row in received)
    result = {"username": username, "devices": devices}
    if path == "/account/client/login":
        result["token"] = token
    return result


def show_error(handler, error, accounts):
    handler.close_connection = True
    if handler.route in DEVICE_API or handler.route in SHARE_API or handler.route in CLIENT_API or handler.route in DIRECTORY_API:
        handler.reply(error.status, json.dumps({"error": str(error)}, ensure_ascii=False).encode("utf-8"))
    elif handler.route == "/account/login":
        login_form(handler, error)
    else:
        origin = accounts.portal_origin()
        href = escape(origin + PORTAL, quote=True) if origin else "/"
        page(handler, "无法打开画布", f'<p class="error" role="alert">{escape(str(error))}</p><a href="{href}">返回账号入口</a>',
             error.status)
