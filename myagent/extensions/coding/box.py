"""本机沙箱：WSL 里的 bubblewrap（D98）。这边只管把话传过去，隔离怎么做的写在 linux/outside.py 顶上。

Sandbox 是两边一样的部分；云端的那份在 cloud.py，别的模块分不出是哪一个。
起不来就抛 ToolError 说清缺什么，**不要在这里改成直接在电脑上跑**。
"""
import base64
import functools
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from ...tools import Tool, ToolError, decode, make_tools, params, run_command, show_output
from ...tools import __file__ as TOOLS

HERE = Path(__file__).resolve().parent / "linux"
KERNEL = Path(TOOLS).resolve().parent
MEMORY, TASKS, LONGEST = "4G", 512, 3600        # 一条命令最多用多少内存、开多少进程、跑多少秒
ROOT = ".orbit-sandbox"                         # 在 WSL 的用户目录下。放在 Windows 盘上的话，读写小文件慢几百倍
FIX = "没有改成直接在电脑上跑。要装的话，在 PowerShell 里：wsl --install -d Ubuntu，再到 Ubuntu 里：sudo apt install bubblewrap python3 git"

# 在 WSL 里跑的安装脚本：查缺什么，把 linux/ 里的脚本放进去。后面接着 DATA、MARK、ROOT 三个值
SETUP = r'''
import base64, json, os, shutil, subprocess, sys
from pathlib import Path
missing = [n for n in ("bwrap", "systemd-run", "git", "openssl") if not shutil.which(n)] + ([] if sys.version_info >= (3, 11) else ["python 3.11 或更新的版本（现在是 %d.%d）" % sys.version_info[:2]])
root = Path.home() / ROOT
bin_ = root / "bin" / MARK
if not missing and not (bin_ / "ok").is_file():
    for name, text in json.loads(base64.b64decode(DATA)).items():
        p = bin_ / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        p.chmod(0o755)
    for old in (root / "bin").iterdir():
        if old.name != MARK:
            shutil.rmtree(old, ignore_errors=True)
    (bin_ / "ok").touch()
root.mkdir(mode=0o700, exist_ok=True)
root.chmod(0o700)
print(json.dumps({"missing": missing, "root": str(root), "bin": str(bin_)}))
'''


def _start(*argv: str) -> list[str]:
    """在 WSL 默认的那个 Linux 里跑。本来就是 Linux 的直接跑。--exec：不经过它的 shell，参数里的 $ 和引号原样传。"""
    return ["wsl.exe", "--cd", "~", "--exec", *argv] if os.name == "nt" else list(argv)


def _scripts() -> dict[str, str]:
    files = {p.name: p for p in HERE.iterdir() if p.suffix == ".py"} | {"bin/get-uv": HERE / "get-uv", "matplotlibrc": HERE / "matplotlibrc"}
    files |= {f"myagent/{n}": KERNEL / n for n in ("tools.py", "progress.py")}
    return {**{n: p.read_text(encoding="utf-8") for n, p in files.items()}, "etc/passwd": "root:x:0:0::/:/bin/false\ncoder:x:1000:1000::/home/coder:/bin/bash\n",
            "etc/group": "coder:x:1000:\nnogroup:x:65534:\n", "etc/hosts": "127.0.0.1 localhost sandbox\n", "bin/python": '#!/bin/sh\nexec python3 "$@"\n'}


async def _run(argv, stdin: bytes, timeout: float = 120, command: str = "", stop=None):
    try:
        return await run_command(_start(*argv), command, timeout, stdin=stdin, stop=stop)
    except FileNotFoundError:
        raise ToolError(f"本机沙箱用不了：没有装 WSL。{FIX}") from None


@functools.cache
def _bundle() -> tuple[str, str]:
    text = json.dumps(_scripts(), ensure_ascii=True, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:12], base64.b64encode(text.encode()).decode()


async def ready(root: str = ROOT) -> dict:
    """沙箱能不能用；脚本换过版本就更新。返回 {root, bin}，都是 WSL 里的路径。"""
    mark, data = _bundle()
    out, err, code = await _run(["python3", "-"], f"DATA = {data!r}\nMARK = {mark!r}\nROOT = {root!r}\n{SETUP}".encode())
    try:
        found = json.loads(out.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ToolError(f"本机沙箱用不了：WSL 没有起来，或者里面没有 python3（退出码 {code}）。{FIX}") from None
    if found["missing"]:
        raise ToolError(f"本机沙箱用不了：WSL 里缺 {'、'.join(found['missing'])}。{FIX}")
    return found


class BoxDown(Exception):
    """一时连不上沙箱：过一会儿再试就行，不用停下来问用户。"""


class Sandbox:
    """一件任务的沙箱：一份项目的副本。每条命令单独开、单独关，副本和装过的依赖留着。"""
    memory = MEMORY
    cloud = False

    def __init__(self, id_: str, project: Path):
        if not re.fullmatch(r"[a-z0-9-]{4,40}", id_):
            raise ValueError(id_)
        self.id, self.project = id_, project
        self.keys: list[dict] = []          # 这件任务能用的密钥 [{name, host, real, fake, max}]，由 work.py 放进来；只在内存里
        self.denied: list[str] = []         # 上一条命令里被挡下的网站
        self.spent: list[str] = []          # 上一条命令里用到上限的密钥
        self.used: dict[str, int] = {}      # 这件任务里每个密钥一共用了几次

    async def _call(self, mode: str, stdin: bytes, timeout: float = 300, command: str = "") -> tuple[bytes, int]:
        """在沙箱里跑一样，返回 (输出, 退出码)。"""
        raise NotImplementedError

    def _head(self) -> bytes:
        """放在标准输入最前面的那一行，见 outside.py。密钥只从这里过，不写进文件，也不上命令行。"""
        return json.dumps({"keys": self.keys}).encode() + b"\n"

    def _told(self, out: bytes, err: bytes, code: int) -> tuple[bytes, int]:
        """看 outside.py 最后写的那一行。"""
        try:
            told = json.loads(decode(err).strip().splitlines()[-1])
        except (ValueError, IndexError):
            told = {}
        if "orbit" not in told:                 # 没有收尾那一行：到了最长时间被停掉，或者沙箱本身没起来
            why = "跑得太久，被停掉了" if code in (15, 143) else f"沙箱没有正常结束（退出码 {code}）：{decode(err).strip()[-300:]}"
            raise ToolError(f"{why}\n{decode(out)[-3000:]}".strip())
        self.denied, self.spent, self.used = told["denied"], told["spent"], self.used | told["used"]
        if told["full"]:
            raise ToolError("命令往磁盘上写得太多，被停掉了")
        return out, told["code"]

    async def put(self, data: bytes):
        """把项目放进去。做到一半断了，再放一次就是。"""
        out, code = await self._call("unpack", data, 600)
        if code:
            raise ToolError(f"项目没有放进沙箱：{decode(out)[-500:]}")

    async def tool(self, name: str, args: dict) -> str:
        """文件工具在沙箱里面跑：副本里要是有指向外面的链接，也只看得到沙箱里的东西。"""
        out, code = await self._call("tool", json.dumps({"name": name, "args": args}).encode())
        try:
            res = json.loads(out)
        except ValueError:
            raise ToolError(f"{name} 没有做成（退出码 {code}）：{decode(out)[-500:]}") from None
        if not res["ok"]:
            raise ToolError(res["text"])
        return res["text"]

    async def shell(self, command: str, timeout: int = 120) -> str:
        out, code = await self._call("shell", command.encode(), min(max(int(timeout), 1), LONGEST), command)
        note = f"[沙箱] 多半是用的内存超过了 {self.memory}，被停掉了" if code == 137 else ""
        return show_output(out, note.encode(), code)

    async def changes(self, before: dict[str, str]) -> tuple[dict, bytes]:
        """(说明, 改动的 zip)。before：带进去时每个文件的指纹。"""
        out, code = await self._call("changes", json.dumps(before).encode(), 600)
        n = int.from_bytes(out[:8], "big")
        if code or not 0 < n < len(out):
            raise ToolError(f"改动没有取出来：{decode(out)[-500:]}")
        return json.loads(out[8:8 + n]), out[8 + n:]

    async def allow(self, sites):
        """这件任务另外放行的网站。写在沙箱外面，里面改不到。"""
        raise NotImplementedError

    async def stop(self):
        """停掉这件任务正在跑的命令，连它开的进程一起。"""
        raise NotImplementedError

    async def rest(self):
        """这一段做完了，先歇着：云端的不歇着要一直花钱。"""

    async def drop(self):
        """删掉副本。装过的依赖留着，下次同一个项目还用。"""
        raise NotImplementedError

    async def drop_deps(self):
        """这个项目装过的依赖也删掉：很久没用了。再用时重装。"""


class Box(Sandbox):
    def __init__(self, id_: str, project: Path, *, root: str = ROOT):
        super().__init__(id_, project)
        self.root = root
        self.deps = f"{re.sub(r'[^a-zA-Z0-9]+', '-', project.name)[:30].strip('-') or 'project'}-{hashlib.sha256(str(project).lower().encode()).hexdigest()[:10]}"
        self.where: dict | None = None

    async def _call(self, mode, stdin, timeout=300, command=""):
        self.where = self.where or await ready(self.root)
        unit = f"orbit-{self.id}-{secrets.token_hex(4)}"
        # XDG_RUNTIME_DIR：不经过登录 shell 的话没有它，systemd-run 找不到用户自己的那份 systemd
        return self._told(*await _run(
            ["bash", "-c", 'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID}"; exec "$@"', "orbit",
             "systemd-run", "--user", "--scope", "-q", "--collect", f"--unit={unit}", "-p", f"MemoryMax={MEMORY}", "-p", "MemorySwapMax=0", "-p", "OOMPolicy=continue", "-p", f"TasksMax={TASKS}",
             "-p", f"RuntimeMaxSec={LONGEST + 60}", "python3", "-I", f"{self.where['bin']}/outside.py", self.where["root"], self.id, self.deps, mode],
            self._head() + stdin, timeout, command, stop=self.stop))

    async def once(self, code: str, given: bytes, timeout: int, need: str = "") -> tuple[dict, bytes]:
        """跑一段代码就删，返回 (说明, 新文件的 zip)。没有网络。回来的两样都不能信：里面的代码改得到它们。"""
        ask = json.dumps({"code": code, "timeout": timeout, "need": need}).encode()
        out, rc = await self._call("once", len(ask).to_bytes(8, "big") + ask + given, timeout + 60)
        n = int.from_bytes(out[:8], "big")
        if rc or not 0 < n <= len(out) - 8:
            why = f"多半是用的内存超过了 {self.memory}，被停掉了" if rc == 137 else decode(out)[-500:]
            raise ToolError(f"这段代码没有正常跑完（退出码 {rc}）：{why}")
        try:
            return dict(json.loads(out[8:8 + n])), out[8 + n:]
        except (TypeError, ValueError):
            raise ToolError("沙箱里回来的结果看不懂，当作没有跑成") from None

    async def allow(self, sites):
        self.where = self.where or await ready(self.root)
        path = f"{self.where['root']}/boxes/{self.id}"
        await _run(["bash", "-c", 'mkdir -p "$1" && cat > "$1/sites"', "orbit", path], "\n".join(sorted(sites)).encode())

    async def stop(self):
        await _run(["bash", "-c", 'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID}"; systemctl --user kill --signal=SIGKILL "$1" 2>/dev/null; true',
                    "orbit", f"orbit-{self.id}-*.scope"], b"", 30)

    async def drop(self):
        await self.stop()
        await self._remove(f"boxes/{self.id}")

    async def drop_deps(self):
        await self._remove(f"deps/{self.deps}")

    async def _remove(self, path: str):
        self.where = self.where or await ready(self.root)
        await _run(["bash", "-c", 'chmod -R u+rwX "$1" 2>/dev/null; rm -rf -- "$1"', "orbit", f"{self.where['root']}/{path}"], b"", 300)


SHELL_ABOUT = ("在沙箱里执行 bash 命令。用于搜索、运行测试、装依赖等。命令一结束，它留在后台的进程也跟着没，"
               "要起服务再访问的写在同一条命令里。装依赖、下载这类慢的把 timeout 设大（最多 3600）。")


def box_tools(box: Sandbox, open_site, use_key=None) -> dict[str, Tool]:
    """给编码子 agent 的工具：名字和参数跟直接在电脑上跑时一样，换成在沙箱里执行；多出申请放行网站、申请用密钥的。"""
    tools = {name: t for name, t in make_tools(Path()).items() if name != "shell"}
    for name, t in tools.items():
        t.run = lambda _name=name, **args: box.tool(_name, args)

    async def shell(command: str, timeout: int = 120) -> str:
        out = await box.shell(command, timeout)
        if box.denied:          # 写在前面：最后一行永远是退出码，结果卡片上的测试结果从那里取
            out = (f"[网络] 没有放行的网站：{'、'.join(box.denied)}。先想想用放行了的软件包站或 GitHub 行不行；"
                   f"确实需要，就用 open_site 说明原因请用户放行。\n{out}")
        if box.spent:
            out = f"[密钥] {'、'.join(box.spent)} 这件任务里能用的次数用完了。真的还需要，用 use_key 再请用户同意。\n{out}"
        return out
    tools["shell"] = Tool("shell", SHELL_ABOUT, params(["command"], command="string", timeout="integer"), shell, outside=True)
    tools["open_site"] = Tool("open_site", "请用户放行一个网站（只能是 https 的域名，比如 example.com）。一次一个，说清楚为什么需要。用户不同意就换别的办法，不要再要一次。",
                              params(["host", "why"], host="string", why="string"), open_site, outside=True)
    if use_key:
        tools["use_key"] = Tool("use_key", "请用户同意用项目 .env 里的一个密钥去连一个网站：name 是密钥的名字，host 是它要发到的域名。同意后命令的环境变量里有一个同名的假值，"
                                "请求发往这个域名时才在沙箱外面换成真的。只在不真的调用就验证不了时才申请，能用假数据测的不要申请。",
                                params(["name", "host", "why"], name="string", host="string", why="string"), use_key, outside=True)
    return tools
