"""守护进程（D97）：网关意外退出，过几秒重新拉起来。`python -m myagent gateway` 跑的就是它，真正的网关是它的子进程。

只做这一件事，不连数据库、不碰模型和渠道，自己出错的机会就少。
- 退出码 0（orbit stop、已经有一个网关在跑）：不再拉起，跟着退出；别的退出码都算崩溃；
- 隔几秒再试，越试越久；连着崩溃 5 次就停手，把原因留下来，下次启动成功时告诉用户。跑满 10 分钟，前面的就不算连着了；
- 正在等着重启时网关不在，orbit stop 连不上它，所以另外用一个文件说“别再拉了”。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

CHILD = "--supervised"
LOCK = "supervisor.lock"
WAITS = (1, 3, 10, 30)       # 第几次崩溃之后等几秒；次数用完就停手
STEADY = 600                 # 跑满这么久再崩溃，重新从第一次算起
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def acquire_lock(home: Path, name: str = "gateway.lock"):
    """单实例锁：拿不到说明已经有一个在跑。返回的文件句柄要一直持有，进程退出时自动释放。"""
    home.mkdir(parents=True, exist_ok=True)
    f = open(home / name, "a+")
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


def _state(home: Path) -> Path:
    return Path(home) / "supervisor.json"


def _stop_file(home: Path) -> Path:
    return Path(home) / "supervisor.stop"


def _crash_file(home: Path) -> Path:
    return Path(home) / "crashed.json"


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict):
    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:              # 别人正好在读，或者磁盘满了：少一条状态，不能因此不管网关
        pass


def _remove(path: Path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _last_line(out: Path, start: int) -> str:
    """这次输出的最后一行：崩溃时是异常的名字和内容。"""
    try:
        with out.open("rb") as f:
            f.seek(start)
            lines = [x for x in f.read().decode("utf-8", errors="replace").splitlines() if x.strip()]
    except OSError:
        return ""
    return lines[-1].strip()[:300] if lines else ""


def supervise(home: Path, cmd: list[str], *, env=None, waits=WAITS, steady: float = STEADY, step: float = 0.3, patience: float = 10.0) -> int:
    """一直看着，直到网关正常退出、用户叫停，或者连着崩溃太多次。返回自己的退出码。"""
    home, out = Path(home), Path(home) / "logs" / "gateway.out"
    out.parent.mkdir(parents=True, exist_ok=True)
    until = time.monotonic() + patience
    while (lock := acquire_lock(home, LOCK)) is None:        # 刚叫停的那个还在收尾，等它走；一直不走就是已经有人看着了
        if time.monotonic() > until:
            return 0
        time.sleep(0.1)
    _remove(_stop_file(home))
    crashes = 0
    try:
        while True:
            _write(_state(home), {"pid": os.getpid(), "crashes": crashes})
            began = time.monotonic()
            with out.open("ab") as f:
                start = f.tell()
                child = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=f, creationflags=NO_WINDOW)
                code = child.wait()
            if code == 0 or _stop_file(home).exists():
                return 0
            crashes = 1 if time.monotonic() - began >= steady else crashes + 1
            why = _last_line(out, start) or f"没有留下原因（退出码 {code}）"
            if crashes > len(waits):
                _write(_crash_file(home), {"count": crashes, "at": time.time(), "why": why})
                return 1
            _write(_state(home), {"pid": os.getpid(), "crashes": crashes, "why": why, "waiting": True})
            until = time.monotonic() + waits[crashes - 1]
            while time.monotonic() < until:
                if _stop_file(home).exists():
                    return 0
                time.sleep(min(step, max(0.0, until - time.monotonic())))
    finally:
        _remove(_state(home))
        _remove(_stop_file(home))
        lock.close()                 # 最后才放：下一个守护进程要等这些都清干净


# ---------------- 给 orbit start / stop / status 和网关用 ----------------
def running(home: Path) -> bool:
    """有没有守护进程在看着。断电会留下旧的状态文件，所以只认锁。"""
    lock = acquire_lock(Path(home), LOCK)
    if lock is not None:
        lock.close()
    return lock is None


def trouble(home: Path) -> dict | None:
    """现在是不是刚崩溃过、正等着重启：{crashes, why}。"""
    st = _read(_state(home)) if running(home) else None
    return st if st and st.get("waiting") else None


def call_off(home: Path, *, wait: float = 5.0) -> bool:
    """叫守护进程别再拉起网关。返回 True：它本来正等着重启，已经取消了。"""
    st = _read(_state(home)) if running(home) else None
    if st is None:
        return False
    _write(_stop_file(home), {"at": time.time()})
    if not st.get("waiting"):
        return False
    deadline = time.monotonic() + wait
    while running(home) and time.monotonic() < deadline:
        time.sleep(0.1)
    return not running(home)


def gave_up(home: Path, *, clear: bool = False) -> dict | None:
    """上次是不是连着崩溃太多次停手了：{count, at, why}。clear：看过就清掉。"""
    st = _read(_crash_file(home))
    if clear:
        _remove(_crash_file(home))
    return st


def main() -> int:
    env = dict(os.environ)       # 先抄一份再读 .env：网关每次起来自己重新读，改过的才生效
    from ..personal.settings import load_env
    home = load_env()
    return supervise(home, [sys.executable, "-m", "myagent", "gateway", CHILD], env=env)
