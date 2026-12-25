"""网关进程管理（D55 ①）：单实例锁、pythonw 后台启动、停止、状态、schtasks 登录自启。"""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from ..personal import names
from .client import GatewayOffline, connect, load_state, request

TASK_NAME = "Orbit Gateway"
# D72 改名前注册的计划任务名：查询和撤销时一并认，免得老用户 orbit autostart off 删不掉旧任务、登录时起两个网关
LEGACY_TASK_NAMES = ("MyAgent Personal Gateway",)


def acquire_lock(home: Path):
    """单实例锁：拿不到说明已经有一个网关在跑。返回的文件句柄要一直持有，进程退出时自动释放。"""
    home.mkdir(parents=True, exist_ok=True)
    f = open(home / "gateway.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w) if os.name == "nt" and w.is_file() else str(exe)


def gateway_cmd() -> list[str]:
    return [_pythonw(), "-m", "myagent", "gateway"]


async def _alive(home: Path) -> bool:
    try:
        c = await connect(home, timeout=2.0)
    except Exception:
        return False
    await c.close()
    return True


def start(home: Path, *, wait: float = 20.0) -> str:
    if asyncio.run(_alive(home)):
        st = load_state(home)
        return f"网关已经在运行（pid {st['pid']}，端口 {st['port']}）。"
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    from ..personal.settings import child_env
    proc = subprocess.Popen(gateway_cmd(), creationflags=flags, stdin=subprocess.DEVNULL, env=child_env(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            return (f"网关启动失败（退出码 {proc.returncode}）。看 {home / 'logs' / 'gateway.out'} 和 myagent.log，"
                    "或用 orbit gateway --foreground 在前台看报错。")
        st = load_state(home)
        if st and st.get("pid") == proc.pid and asyncio.run(_alive(home)):
            return f"网关已启动（pid {proc.pid}，端口 {st['port']}）。"
        time.sleep(0.3)
    return f"网关进程已拉起（pid {proc.pid}），但 {wait:.0f} 秒内没准备好；稍后用 orbit status 看。"


def stop(home: Path, *, wait: float = 20.0) -> str:
    try:
        asyncio.run(request(home, {"type": "shutdown"}, until="bye"))
    except GatewayOffline:
        return "网关没在运行。"
    deadline = time.time() + wait
    while time.time() < deadline:   # 网关退出前要等后台记忆任务收尾
        if load_state(home) is None:
            return "网关已停止。"
        time.sleep(0.3)
    return "已发出停止信号，网关还在收尾（后台记忆任务）；稍后用 orbit status 确认。"


def status(home: Path) -> str:
    st = load_state(home)
    try:
        msg = asyncio.run(request(home, {"type": "status"}, until="status"))
    except GatewayOffline as e:
        return f"网关：离线。{e}\n自启：{autostart_state()}"
    nxt = msg.get("next_job") or {}
    lines = [f"网关：在线（pid {st['pid']}，端口 {st['port']}）",
             f"记忆召回：{'开' if msg.get('recall') else '关'}",
             f"手机入口：{names.table().get(msg['remote'], msg['remote']) if msg.get('remote') else '没有连上'}；正在运行：{'是' if msg.get('busy') else '否'}",
             f"下一个定时任务：{nxt.get('name', '无')} {nxt.get('at', '')}".rstrip(),
             f"自启：{autostart_state()}"]
    return "\n".join(lines)


# ---------- 登录自启（schtasks，用户级，不要管理员权限） ----------
def _schtasks(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, encoding="mbcs" if os.name == "nt" else None,
                          errors="replace")


def _registered() -> list[str]:
    return [n for n in (TASK_NAME, *LEGACY_TASK_NAMES) if _schtasks("/Query", "/TN", n).returncode == 0]


def autostart_state() -> str:
    if os.name != "nt":
        return "仅支持 Windows"
    return "已注册（登录时运行）" if _registered() else "未注册"


def autostart(on: bool) -> str:
    if os.name != "nt":
        return "登录自启目前只支持 Windows 计划任务。"
    if not on:
        names = _registered()
        if not names:
            return "本来就没有注册登录自启。"
        failed = [r for r in (_schtasks("/Delete", "/TN", n, "/F") for n in names) if r.returncode != 0]
        return "已取消登录自启。" if not failed else f"取消失败：{(failed[0].stderr or failed[0].stdout).strip()}"
    for name in LEGACY_TASK_NAMES:       # 换成新名字注册前先删掉旧任务，免得登录时起两个网关
        _schtasks("/Delete", "/TN", name, "/F")
    cmd = subprocess.list2cmdline(gateway_cmd())
    r = _schtasks("/Create", "/TN", TASK_NAME, "/TR", cmd, "/SC", "ONLOGON", "/RL", "LIMITED", "/F")
    if r.returncode != 0:
        return f"注册失败：{(r.stderr or r.stdout).strip()}"
    return f"已注册登录自启（计划任务“{TASK_NAME}”）：{cmd}\n撤销：orbit autostart off"
