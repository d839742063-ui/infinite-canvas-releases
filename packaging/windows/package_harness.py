"""Stage a private, relocatable Windows Node runtime and the locked dsh ACP profile."""
import hashlib
import os
import json
from pathlib import Path
import shutil
import sys
import zipfile

NODE = "node-v26.15.1-win-x64"
ARCHIVE_SHA256 = "d2547f11d5f9b9d227c73ae32ce7c47ea9acfdf1fe77421268909c5e0c37de1e"
DSH = "node_modules/@deepseek-ai/dsh"
# Imports used by the pinned bin launcher plus the two bundles in canvas_harness.workspace.
# Do not ship dsh's browser, terminal, Office, inspector or speech application bundles.
ROOTS = ["@deepseek-ai/dsh-" + name for name in (
    "acp-app", "app-boot", "atomic-write", "base", "cmdline", "home-paths", "http-proxy",
    "launch-environment", "official-bundles", "plugin-manager")] + ["commander"]


def dependencies(cache, packages):
    selected = {DSH}
    pending = [DSH]
    while pending:
        key = pending.pop()
        entry = packages[key]
        if key == DSH:
            names = ROOTS
        else:
            names = set(entry.get("dependencies", {})) | set(entry.get("peerDependencies", {})) | set(entry.get("optionalDependencies", {}))
        for name in names:
            parent = key
            while True:
                child = (parent + "/" if parent else "") + "node_modules/" + name
                if child in packages and (cache / child / "package.json").is_file():
                    if child not in selected:
                        selected.add(child)
                        pending.append(child)
                    break
                if not parent:
                    if key == DSH or name in entry.get("dependencies", {}):
                        raise RuntimeError(f"Missing {name} for {key}. Rebuild the npm cache using npm ci.")
                    break
                parent = parent.rsplit("node_modules/", 1)[0].rstrip("/")
    return sorted(selected)


def stage(tools, target):
    lock = Path(__file__).with_name("harness") / "package-lock.json"
    packages = json.loads(lock.read_text("utf-8"))["packages"]
    cache = tools / ("dsh-" + packages[DSH]["version"])
    if json.loads((cache / lock.name).read_text("utf-8")) != json.loads(lock.read_text("utf-8")):
        raise RuntimeError("Harness cache does not match the project lockfile.")
    archive = tools / (NODE + ".zip")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise RuntimeError("Unexpected Node.js archive checksum.")
    target.mkdir()
    with zipfile.ZipFile(archive) as z:
        for name in ("node.exe", "LICENSE"):
            (target / name).write_bytes(z.read(NODE + "/" + name))
    notices = []
    for key in dependencies(cache, packages):
        source = cache / key
        spec = packages[key]
        info = json.loads((source / "package.json").read_text("utf-8"))
        if spec["version"] != info["version"]:
            raise RuntimeError("Unexpected package version for " + key)
        notices.append(f'{info["name"]} {spec["version"]}  {spec.get("license","")}  {spec["resolved"]}')
        # Preserve JS, native Windows x64 libraries, templates, locales, package metadata and licenses.
        # Each nested dependency is copied separately from its own entry in the lockfile.
        ignore = shutil.ignore_patterns("node_modules", ".bin", "*.map", "*.ts", "*.mts", "*.cts",
                                        "*.pdb", "test", "tests", "__tests__", "examples", ".github", "docs",
                                        "darwin-*", "linux-*", "win32-arm64", "win32-ia32")
        shutil.copytree(source, target / key, ignore=ignore, dirs_exist_ok=True)
    (target / "packages.txt").write_text("\n".join(notices), "utf-8")
    # List only installed files. Unknown files are left in place on uninstall.
    lines = []
    for folder, _, files in os.walk(target, topdown=False):
        relative = Path(folder).relative_to(target.parent)
        for name in files:
            path = str(relative / name).replace("$", "$$")
            lines.append(f'Delete "$INSTDIR\\{path}"')
        lines.append('RMDir "$INSTDIR\\' + str(relative).replace("$", "$$") + '"')
    (target.parent.parent / "harness-uninstall.nsh").write_text("\n".join(lines), "utf-8-sig")
    print(f"Staged Node and {len(notices)} Harness packages")


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]))
