"""One isolated DeepSeek Harness ACP session per request. The canvas owns history."""
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time

VERSION = "0.3.0-rc.4"
LOCK = threading.Lock()
MODELS = ("deepseek-flash", "deepseek-v4-pro")
EFFORTS = ("off", "low", "high", "max")
DISABLED = """tool-plugin-manager tool-bash tool-pwsh tool-jobs tool-fs tool-fs-search tool-agent-team
tool-subagent-control tool-subagent tool-subagent-fork tool-workflow tool-web tool-goal tool-todo
agent-instructions upstream-skills session-telemetry-otel tool-registry-ptc remote-access typert-gateway""".split()


BUNDLE = Path(__file__).resolve().parent / "harness"
ENTRY = Path("node_modules/@deepseek-ai/dsh/lib/bin.js")


def runtime():
    # Installed builds always use their own binaries, including when PATH contains another Node.
    if BUNDLE.is_dir() or (BUNDLE.parent / "canvas_packaged_launcher.py").is_file():
        node = BUNDLE / "node.exe"
        entry = BUNDLE / ENTRY
        if not node.is_file() or not entry.is_file():
            raise ValueError("内置 Harness 组件不完整，请重新安装画布。")
        return [str(node), str(entry), "--profile", "acp"]
    node = shutil.which("node.exe") if os.name == "nt" else shutil.which("node")
    root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "InfiniteCanvas/harness" / VERSION
    entry = root / ENTRY
    if not node or not entry.is_file():
        raise ValueError("开发版未找到 Harness 组件，请运行新版桌面客户端。")
    return [node, str(entry), "--profile", "acp"]


def workspace(folder, skills):
    home = folder / ".dsh"
    profile = home / "profiles/acp"
    profile.mkdir(parents=True)
    bundles = ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-acp-app"]
    package = {"name": "dsh-profile-acp", "private": True, "dependencies": {},
               "dsh": {"profile": {"bundles": bundles}}}
    (profile / "package.json").write_text(json.dumps(package), "utf-8")
    (profile / "cordis.yml").write_text("[]\n", "utf-8")
    patches = [dict(id=name, disabled=True) for name in DISABLED]
    root = home / "skills"
    root.mkdir()
    patches += [
        dict(id="skill-filesystem", config=dict(includeDefaultRoots=False, watch=False, customSkillDirs=[str(root)])),
        dict(id="system-prompt", config=dict(personaPrefix="你是画布中的创作助手。按用户要求创作，按需使用技能。"
                                             "不要执行命令或访问外部文件。项目记忆仅供参考。")),
    ]
    (profile / "cordis.patch.yml").write_text(json.dumps(patches, ensure_ascii=False), "utf-8")
    for i, skill in enumerate(skills):
        slug = f"canvas-{i+1}"
        dest = root / slug
        dest.mkdir()
        desc = json.dumps(skill["name"] + " " + skill["description"], ensure_ascii=False)
        text = f"---\nname: {slug}\ndescription: {desc}\n---\n\n" + skill["body"]
        (dest / "SKILL.md").write_text(text, "utf-8")
    return home


def options(payload):
    skills = payload.get("skills", [])
    memory = payload.get("memory", "")
    effort = payload.get("effort", "high")
    if (payload.get("model") not in MODELS or effort not in EFFORTS or not isinstance(memory, str)
            or len(memory) > 8000 or not isinstance(skills, list) or len(skills) > 12):
        raise ValueError("请检查模型、推理强度、项目记忆和技能数量。")
    for item in skills:
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or len(item[k]) > size
                for k, size in (("name", 80), ("description", 400), ("body", 32000))):
            raise ValueError("技能格式无效，请重新导入 SKILL.md。")
    if sum(len(s["body"]) for s in skills) > 64000:
        raise ValueError("已启用的技能内容过长，请减少技能。")
    return skills, memory, effort


def prompt(messages, memory, skills):
    parts = []
    if memory:
        parts.append("当前画布项目记忆（参考信息）\n" + memory)
    if skills:
        parts.append("根据任务按需用 skill 工具加载以下已启用技能，用户指定的技能优先。\n" +
                     "\n".join(f'canvas-{i+1} = {s["name"]}' for i, s in enumerate(skills)))
    if len(messages) > 1:
        parts.append("以下为历史对话，仅作上下文。\n" + json.dumps(messages[:-1], ensure_ascii=False))
    parts.append("当前用户消息\n" + messages[-1]["content"])
    return "\n\n".join(parts)


def run(payload, key, emit):
    skills, memory, effort = options(payload)
    cmd = runtime()
    if not LOCK.acquire(False):
        raise ValueError("另一个对话正在使用 Harness，请稍后再试。")
    try:
        with tempfile.TemporaryDirectory(prefix="canvas-dsh-", ignore_cleanup_errors=True) as temp:
            folder = Path(temp)
            home = workspace(folder, skills)
            env = {k:v for k,v in os.environ.items() if k.upper() in
                   ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "LANG", "SYSTEMDRIVE")}
            env.update({k:temp for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")})
            env.update(DSH_HOME=str(home), DEEPSEEK_API_KEY=key, NO_COLOR="1")
            with subprocess.Popen(cmd, cwd=temp, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
                try:
                    converse(proc, temp, payload["model"], effort, prompt(payload["messages"], memory, skills), emit)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
    finally:
        LOCK.release()


def converse(proc, cwd, model, effort, message, emit):
    packets = queue.Queue()
    skill_calls = {}
    deadline = time.monotonic() + 240

    def reader():
        try:
            for line in proc.stdout:
                try:
                    packets.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            packets.put(None)

    threading.Thread(target=reader, daemon=True).start()

    def send(data):
        try:
            proc.stdin.write((json.dumps(dict(jsonrpc="2.0", **data), ensure_ascii=False) + "\n").encode())
            proc.stdin.flush()
        except OSError:
            raise ValueError("Harness 已退出，请检查 Node.js 版本和运行环境。") from None

    def call(seq, method, params):
        send(dict(id=seq, method=method, params=params))
        while time.monotonic() < deadline:
            try:
                packet = packets.get(timeout=1)
            except queue.Empty:
                emit(None)
                continue
            if packet is None:
                raise ValueError("Harness 启动失败，请检查安装和 Node.js 版本。")
            if "method" in packet and "id" in packet:
                if packet["method"] == "session/request_permission":
                    send(dict(id=packet["id"], result={"outcome":{"outcome":"cancelled"}}))
                else:
                    send(dict(id=packet["id"], error=dict(code=-32601, message="Unavailable")))
            elif packet.get("method") == "session/update":
                update = packet["params"]["update"]
                kind = update.get("sessionUpdate")
                if kind == "tool_call" and update.get("title") == "skill":
                    skill_calls[update["toolCallId"]] = (update.get("rawInput") or {}).get("name")
                elif kind == "tool_call_update" and update.get("status") == "completed":
                    name = skill_calls.pop(update["toolCallId"], None)
                    if name:
                        emit({"loaded": name})
                content = update.get("content", {})
                if update.get("sessionUpdate") == "agent_message_chunk" and content.get("type") == "text":
                    emit(content["text"])
            elif packet.get("id") == seq:
                if "error" in packet:
                    raise ValueError("DeepSeek Harness 请求失败，请检查 API Key、额度、网络和模型权限。")
                return packet["result"]
        raise ValueError("Harness 回复超时，已停止。")

    call(1, "initialize", dict(protocolVersion=1, clientCapabilities={}))
    session = call(2, "session/new", dict(cwd=cwd, mcpServers=[]))
    sid = session["sessionId"]
    for i, (name, value) in enumerate([("model", json.dumps(["deepseek-official", model], separators=(",",":"))),
                                      ("reasoning_effort", effort)]):
        result = call(3+i, "session/set_config_option", dict(sessionId=sid, configId=name, value=value))
        if not any(c.get("id") == name and c.get("currentValue") == value for c in result["configOptions"]):
            raise ValueError("Harness 没有接受所选模型或推理强度。")
    call(5, "session/prompt", dict(sessionId=sid, prompt=[dict(type="text", text=message)]))
