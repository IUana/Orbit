"""工具层：每个工具 = 名字 + 描述 + JSON Schema + 执行函数。失败时抛 ToolError，由循环转成 is_error 结果。"""
import asyncio
import inspect
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .progress import ProgressWatcher, collapse_cr, with_git_progress

MAX_OUTPUT = 30_000  # 单个工具结果的字符上限
PROGRESS_GRACE = 60      # 秒：下载 / clone 还在往前走时，最后一次有进展之后再等这么久才算超时
PROGRESS_MAX = 3600      # 秒：有进展也不能无限跑
# 名字像密钥的环境变量。PWD 单独成词时是当前目录，不算
SECRET_NAME = re.compile(r"(?i)(?:^|_)(?:\w*KEY|\w*TOKENS?|\w*SECRETS?|PASS|\w*PASSWORD|\w*PASSWD|CREDENTIALS?|AUTH|COOKIES?|DSN)(?:_|$)|_PWD$")


class ToolError(Exception):
    """工具的“正常失败”：文本会原样返回给模型，让它自己修正。"""


class External(str):
    """工具这一次的结果里带着外部内容，但它不总是这样（比如翻以前的对话）。总是这样的直接标 untrusted。"""


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Callable[..., object]   # 同步函数或 async 函数都可以
    read_only: bool = False      # 权限层用：只读工具可以免审批
    untrusted: bool = False      # 结果来自外部内容（论文摘要、代码仓库）：这次 run 打上 tainted，结果也记进日志（external）
    describe: Callable[[dict], str] | None = None   # 审批卡片上给人看的一句话（参数本身看不出后果时用）
    outside: bool = False        # 会动数据库以外的东西（文件、命令、别的程序）：做到一半被强行结束的话，重启后查不出做没做（D97）
    resume: Callable[[dict], str] | None = None     # 断在这一步也能接着做：拿存着的进度问它放不放心，放心就返回空串，不放心说清哪里可能只做了一半

    def schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.parameters}}

    async def call(self, **args) -> str:
        result = self.run(**args)
        if inspect.isawaitable(result):
            result = await result
        return result


def params(required=(), **props) -> dict:
    """简写 JSON Schema：params(["path"], path="string", limit="integer")。"""
    return {"type": "object", "required": list(required),
            "properties": {k: (v if isinstance(v, dict) else {"type": v}) for k, v in props.items()}}


def truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    """保留头和尾：报错信息通常在末尾，文件开头通常是上下文。"""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n\n... [省略 {len(text) - limit} 个字符] ...\n\n{text[-half:]}"


def resolve_within(root: Path, path: str) -> Path:
    """最小的路径护栏：不许跳出 root。coding 工具和笔记工具共用。"""
    p = (root / path).resolve()
    if not p.is_relative_to(root.resolve()):
        raise ToolError(f"路径 {path} 在工作区之外，拒绝访问")
    return p


def decode(raw: bytes) -> str:
    # 子进程输出的编码不由我们决定：Python/git 多为 UTF-8，
    # 而中文 Windows 上 PowerShell 和原生命令写进管道的是 OEM 代码页（GBK）
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("oem" if os.name == "nt" else "latin-1", errors="replace")
    return text.replace("\r\n", "\n")


async def _kill_tree(proc):
    """连子进程一起杀。Windows 上只杀 PowerShell 的话，它启动的 git / curl 会变成孤儿，用户按了 Esc 还在后台继续下载。"""
    if os.name == "nt" and proc.returncode is None:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await killer.wait()
        except OSError:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


def command_env(hide=()) -> dict[str, str]:
    """命令能看到的环境变量：去掉像密钥的，和 hide 里点名的。为什么（D98）：.env 会读进 os.environ，原样传下去的话，
    模型写的命令、项目里的脚本、装的包都拿得到模型和邮箱的密钥。"""
    env = {k: v for k, v in os.environ.items() if k not in hide and not SECRET_NAME.search(k)}
    return {**env, "PYTHONUTF8": "1"}       # 让 Python 子进程输出 UTF-8


async def run_command(argv, command: str, timeout: float, *, cwd=None, env=None, stdin: bytes | None = None, stop=None) -> tuple[bytes, bytes, int]:
    """跑一条命令，返回 (标准输出, 标准错误, 退出码)。边跑边报进度，超时或被中断时连子进程一起杀。
    stop：杀之前先做的事（async），比如命令其实跑在别的系统里，光杀这边的不够。"""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=None if stdin is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, creationflags=0 if stdin is None else getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out, err = bytearray(), bytearray()
    watch = ProgressWatcher(command, cwd or Path())

    async def pump(stream, buf, name):      # 边跑边读：进度要实时给用户看，不能等命令结束一次性拿
        while chunk := await stream.read(65536):
            buf += chunk
            watch.feed(chunk, name)

    async def give():
        if stdin is not None:
            try:
                proc.stdin.write(stdin)
                await proc.stdin.drain()
            except ConnectionError:         # 没读完就退出了：看退出码
                pass
            proc.stdin.close()
    work = asyncio.gather(give(), pump(proc.stdout, out, "out"), pump(proc.stderr, err, "err"), proc.wait())
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        while not (await asyncio.wait({work}, timeout=0.3))[0]:
            watch.poll()
            # 看得到进展的下载 / clone 不按 timeout 掐断：眼看着进度条走到一半被杀掉最没道理
            deadline = max(start + timeout, min(watch.last_advance + PROGRESS_GRACE, start + PROGRESS_MAX))
            if loop.time() > deadline:
                raise ToolError(f"命令超时（{timeout}s）。长任务请加大 timeout 或放到后台")
        work.result()
    finally:        # 超时，或用户 /stop：先杀子进程，别留孤儿进程
        if not work.done():
            work.cancel()
            if stop:
                await stop()
            await _kill_tree(proc)
            await asyncio.gather(work, return_exceptions=True)
    return bytes(out), bytes(err), proc.returncode


def show_output(out: bytes, err: bytes, code: int) -> str:
    out, err = collapse_cr(decode(out)), collapse_cr(decode(err))
    return truncate(out + (f"\n[stderr]\n{err}" if err else "") + f"\n[exit code {code}]")


def _save(p: Path, text: str):
    """已有的文件保持原来的换行：不然改一行，整个文件每一行都算改过。"""
    if p.is_file():
        crlf = b"\r\n" in p.read_bytes()
        p.write_bytes(text.replace("\n", "\r\n" if crlf else "\n").encode("utf-8"))
    else:
        p.write_text(text, encoding="utf-8")


def make_tools(cwd: Path, hide=()) -> dict[str, Tool]:
    """coding agent 的四个工具。Personal Agent 的 coding sub-agent 原样复用它们，沙箱里的文件工具也是它（D98）。
    hide：另外还有哪些环境变量不给命令看。"""

    def read_file(path: str, offset: int = 1, limit: int = 2000) -> str:
        p = resolve_within(cwd, path)
        if not p.is_file():
            raise ToolError(f"文件不存在: {path}")
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        chunk = lines[offset - 1: offset - 1 + limit]
        body = "\n".join(f"{i:>6}\t{line}" for i, line in enumerate(chunk, start=offset))
        rest = len(lines) - (offset - 1 + len(chunk))
        if rest > 0:
            body += f"\n... 还有 {rest} 行，用 offset={offset + len(chunk)} 继续读"
        return truncate(body)

    def write_file(path: str, content: str) -> str:
        p = resolve_within(cwd, path)
        p.parent.mkdir(parents=True, exist_ok=True)
        _save(p, content)
        return f"已写入 {path}（{len(content.splitlines())} 行）"

    def edit_file(path: str, old_text: str, new_text: str) -> str:
        p = resolve_within(cwd, path)
        if not p.is_file():
            raise ToolError(f"文件不存在: {path}。新建文件请用 write_file")
        text = p.read_text(encoding="utf-8")
        count = text.count(old_text)
        if count == 0:
            raise ToolError("old_text 在文件中找不到。先用 read_file 看当前内容，"
                            "注意空格、缩进和换行必须完全一致（不要带行号前缀）")
        if count > 1:
            raise ToolError(f"old_text 出现了 {count} 次，不唯一。请多带几行上下文让它唯一")
        _save(p, text.replace(old_text, new_text, 1))
        return f"已编辑 {path}"

    async def shell(command: str, timeout: int = 120) -> str:
        if os.name == "nt":
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", with_git_progress(command)]
        else:
            argv = ["bash", "-lc", with_git_progress(command)]
        return show_output(*await run_command(argv, command, timeout, cwd=cwd, env=command_env(hide)))

    tools = [
        Tool("read_file", "读取文本文件，输出带行号。大文件用 offset/limit 分段读。",
             params(["path"], path="string", offset="integer", limit="integer"), read_file, read_only=True),
        Tool("write_file", "创建新文件或整体覆盖文件。修改已有文件优先用 edit_file。",
             params(["path", "content"], path="string", content="string"), write_file, outside=True),
        Tool("edit_file", "精确替换：old_text 必须与文件内容逐字一致且只出现一次。",
             params(["path", "old_text", "new_text"], path="string", old_text="string", new_text="string"),
             edit_file, outside=True),
        Tool("shell", "在工作区执行 shell 命令（Windows 上是 PowerShell）。用于搜索、运行测试、git 等。"
             "下载文件用 curl.exe -L -o 文件名 URL（用户能看到实时进度），大文件和 git clone 把 timeout 设大。",
             params(["command"], command="string", timeout="integer"), shell, outside=True),
    ]
    return {t.name: t for t in tools}