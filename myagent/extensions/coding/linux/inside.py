"""沙箱里面的那一半（D98）：解开项目、跑文件工具和命令、把改动打包带出去。只用标准库和内核的 tools.py。

跑它的是只读挂进来的脚本和系统自带的 python，前面几条命令改不到它；它做的事也都在沙箱里，跟着链接走也出不去。
"""
import asyncio
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

WS = Path("/ws")
SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pnpm-store", ".next", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".idea", ".gradle", "site-packages"}
MAX_FILES, MAX_TOTAL = 2000, 50 * 2**20
GIT = ["git", "-c", "user.name=start", "-c", "user.email=start@sandbox", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"]


def put(data: bytes) -> int:
    """把项目放进来，另外建一个只有起点的 git 仓库：方便它看自己改了什么，也让 .gitignore 管用。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            path, text = WS / info.filename, z.read(info)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text)
            path.chmod(0o755 if text[:2] == b"#!" else 0o644)
        count = len(z.infolist())
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "start"]):
        subprocess.run([*GIT, *args], cwd=WS, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return count


def unpack():
    print(put(sys.stdin.buffer.read()))


def tool():
    """文件工具就是内核那几个，只是在里面跑。"""
    sys.path.insert(0, "/orbit")
    from myagent.tools import ToolError, make_tools
    req = json.load(sys.stdin)
    try:
        out = {"ok": True, "text": asyncio.run(make_tools(WS)[req["name"]].call(**req["args"]))}
    except (ToolError, TypeError) as e:
        out = {"ok": False, "text": str(e)}
    except (OSError, UnicodeError) as e:
        out = {"ok": False, "text": f"{type(e).__name__}: {e}"}
    print(json.dumps(out))


def forward():
    """里面的程序都以为有个普通的 http 代理在 127.0.0.1:3128；这里把它转到外面那个套接字上。"""
    server = socket.create_server(("127.0.0.1", 3128), backlog=64)

    def pour(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        for s, how in ((a, socket.SHUT_RD), (b, socket.SHUT_WR)):
            try:
                s.shutdown(how)
            except OSError:
                pass

    def accept():
        while True:
            conn, _ = server.accept()
            out = socket.socket(socket.AF_UNIX)
            try:
                out.connect("/run/orbit/proxy.sock")
            except OSError:
                conn.close()
                continue
            for a, b in ((conn, out), (out, conn)):
                threading.Thread(target=pour, args=(a, b), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()


def shell() -> int:
    command = sys.stdin.buffer.read().decode()
    forward()       # pipefail：pytest | tail 这种写法，不然看到的是 tail 的退出码，测试没过也像是过了
    code = subprocess.run(["/bin/bash", "-o", "pipefail", "-c", command], cwd=WS, stdin=subprocess.DEVNULL).returncode
    return code if code >= 0 else 128 - code         # 被信号停掉的，写法和 bash 一样


def listed() -> list[str]:
    """现在有哪些文件：优先按 .gitignore 来，git 用不了就自己走一遍。"""
    r = subprocess.run([*GIT, "ls-files", "-co", "--exclude-standard", "-z"], cwd=WS, capture_output=True)
    if r.returncode == 0:
        names = [os.fsdecode(n) for n in r.stdout.split(b"\0") if n]
    else:
        names = [str((Path(base) / f).relative_to(WS)) for base, _, files in os.walk(WS) for f in files]
    return [n for n in names if not SKIP & set(Path(n).parts[:-1])]


def changed(before: dict) -> tuple[dict, bytes]:
    """和带进来时不一样的文件打成 zip，另外给一段说明：删了哪些、哪些带不出去。
    before：带进来时每个文件的指纹，由外面给：里面存的起点可能被改过，不能信。"""
    told = {"deleted": [], "skipped": {}, "too_many": False}
    buf, total, count = io.BytesIO(), 0, 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for name in sorted({*before, *listed()}):
            path = WS / name
            if name.endswith("/"):
                told["skipped"][name] = "里面另有一个 git 仓库"
            elif not name.isprintable():
                told["skipped"][ascii(name)] = "文件名里有特殊字符"
            elif os.path.lexists(path) and os.path.realpath(path) != str(path):
                told["skipped"][name] = "是链接"
            elif not path.is_file():
                if name in before:
                    told["deleted"].append(name)
            else:
                size = path.stat().st_size
                data = path.read_bytes() if size <= MAX_TOTAL else b""
                if size <= MAX_TOTAL and before.get(name) == hashlib.sha256(data).hexdigest():
                    continue
                count, total = count + 1, total + size
                if count > MAX_FILES or total > MAX_TOTAL:
                    told["too_many"] = True
                    break
                z.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED)
    return told, buf.getvalue()


def changes():
    told, data = changed(json.load(sys.stdin))
    head = json.dumps(told).encode()
    sys.stdout.buffer.write(len(head).to_bytes(8, "big") + head + data)


def once():
    """跑一段 Python：放好给它的文件，跑，把新出来的文件打包（D98 第 4 步）。网络在外面就没有接上。
    标准输入：八字节长度 + JSON{code, timeout, need} + 文件的 zip；need 是要用的那套库的版本，没装好就不跑，让外面先装。"""
    raw = sys.stdin.buffer.read()
    n = int.from_bytes(raw[:8], "big")
    ask, told, data = json.loads(raw[8:8 + n]), {}, b""
    ok = Path("/deps/ok")
    if ask["need"] and not (ok.is_file() and ok.read_text() == ask["need"]):
        told = {"install": True}
    else:
        given = {}
        with zipfile.ZipFile(io.BytesIO(raw[8 + n:])) as z:
            for info in z.infolist():
                (WS / info.filename).write_bytes(text := z.read(info))
                given[info.filename] = hashlib.sha256(text).hexdigest()
        desk = Path("/tmp/orbit")
        desk.mkdir()
        (desk / "main.py").write_text(ask["code"], encoding="utf-8")
        if Path("/deps/mpl").is_dir():          # 字体表事先建好了，不然每次画图都要重建一遍
            shutil.copytree("/deps/mpl", desk / "mpl")
        env = {**os.environ, "PYTHONPATH": "/ws", "MPLCONFIGDIR": str(desk / "mpl"), "MATPLOTLIBRC": "/orbit/matplotlibrc", "OPENBLAS_NUM_THREADS": "4"}
        begun = time.monotonic()
        with open(desk / "out", "wb") as out:
            try:
                code = subprocess.run(["python", str(desk / "main.py")], cwd=WS, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, timeout=ask["timeout"]).returncode
            except subprocess.TimeoutExpired:
                code = None
        seconds, text = time.monotonic() - begun, (desk / "out").read_bytes()
        told, data = changed(given)
        told |= {"code": code, "seconds": seconds, "text": (text if len(text) < 200_000 else text[:100_000] + b"\n...\n" + text[-100_000:]).decode("utf-8", "replace")}
    head = json.dumps(told).encode()
    sys.stdout.buffer.write(len(head).to_bytes(8, "big") + head + data)


if __name__ == "__main__":
    sys.exit({"unpack": unpack, "tool": tool, "shell": shell, "changes": changes, "once": once}[sys.argv[1]]())
