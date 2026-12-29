"""网关进程管理（D55 ①）：单实例锁、pythonw 后台启动、停止、状态、schtasks 登录自启。"""
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from ..personal import names
from . import supervise
from .client import GatewayOffline, connect, load_state, request
from .supervise import acquire_lock  # noqa: F401（网关和测试从这里取单实例锁）

TASK_NAME = "Orbit Gateway"
# D72 改名前注册的计划任务名：查询和撤销时一并认，免得老用户 orbit autostart off 删不掉旧任务、登录时起两个网关
LEGACY_TASK_NAMES = ("MyAgent Personal Gateway",)


def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w) if os.name == "nt" and w.is_file() else str(exe)


def gateway_cmd() -> list[str]:
    """拉起来的是守护进程，网关是它的子进程（supervise.py）。登录自启注册的也是这一条。"""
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
    if supervise.trouble(home):          # 刚崩溃过、正等着重启：不等了，现在就重来
        supervise.call_off(home)
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    from ..personal.settings import child_env
    began = time.time()
    proc = subprocess.Popen(gateway_cmd(), creationflags=flags, stdin=subprocess.DEVNULL, env=child_env(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    deadline = time.time() + wait
    while time.time() < deadline:
        st = load_state(home)
        if st and st.get("started_at", 0) >= began and asyncio.run(_alive(home)):       # 早先留下的状态文件不算
            return f"网关已启动（pid {st['pid']}，端口 {st['port']}）。"
        if proc.poll() is not None:
            return (f"网关启动失败{_why(supervise.gave_up(home)) or f'（退出码 {proc.returncode}）'}。看 {home / 'logs' / 'gateway.out'} 和 myagent.log，"
                    "或用 orbit gateway --foreground 在前台看报错。")
        st = supervise.trouble(home)
        if st and st["crashes"] > 1:     # 不是碰巧一次：别让用户干等
            return f"网关一启动就崩溃{_why(st)}。还会再试几次，用 orbit status 看结果；日志在 {home / 'logs' / 'gateway.out'}。"
        time.sleep(0.3)
    return "网关还没准备好；稍后用 orbit status 看。"


def _why(st: dict | None) -> str:
    """崩溃的原因给人看：里面可能带着密钥之类，过一遍脱敏。"""
    if not st:
        return ""
    from ..personal.memory.write_filter import SENSITIVE_REASONS, rejection_reason
    why = str(st.get("why") or "")
    if rejection_reason(why) in SENSITIVE_REASONS:
        why = "原因里有敏感内容，看日志"
    return f"，已经连着崩溃 {st.get('count') or st.get('crashes')} 次：{why}"


def stop(home: Path, *, wait: float = 20.0) -> str:
    waiting = supervise.call_off(home)       # 先告诉守护进程别再拉了：网关收尾时出错退出，也不该又起来
    deadline = time.time() + wait
    while True:
        try:
            asyncio.run(request(home, {"type": "shutdown"}, until="bye"))
            break
        except GatewayOffline:
            if waiting:
                return "网关刚崩溃过、正等着重启，已经取消。"
            if not supervise.running(home) or time.time() > deadline:
                return "网关没在运行。"
            time.sleep(0.3)                  # 正在启动，还没开始收消息：等它起来再叫停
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
        state = _why(supervise.trouble(home) or supervise.gave_up(home)).removeprefix("，")
        return f"网关：离线。{state + '。' if state else ''}{e}\n自启：{autostart_state()}"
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
