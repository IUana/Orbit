"""在 Linux 里、沙箱外面跑的那一半：搭好沙箱，把里面的程序放进去跑，管着它的网（D98）。只用标准库，不 import myagent。

本机（WSL，box.py 拼的命令）：python3 -I outside.py <根目录> <任务> <依赖目录名> <unpack|tool|shell|changes|once>
云端（E2B 的虚拟机，cloud.py 拼的命令，在里面当管理员）：python3 -I outside.py vm <同上四种> <存着输入的文件>，另有 enter、halt，见下面

标准输入第一行是 JSON：这次能用的密钥；后面的原样给里面。里面的输出（含报错）走标准输出；最后往标准错误写一行 JSON：
退出码、被挡下的网站、密钥用了几次、有没有因为写满磁盘被停掉。里面的程序碰不到标准错误这一路，所以那一行可以信。

本机的隔离靠五层，少哪层都有洞：
- 看不到：只挂 /usr、几个必要的 /etc 文件、这件任务自己的目录。用户目录、/mnt 下的 Windows 盘都不存在；
- 连不出去：单独的网络，只剩一个本机套接字通到外面的代理（proxy.py）；
- 系统调用过滤：只断网挡不住 vsock，那是虚拟机和 Windows 之间的专用通道，实测能从里面直接连上 Windows；
- 用量上限：内存、进程数、最长时间由 systemd 管（见 box.py），磁盘在这里看着；
- 一条命令一个沙箱：命令一结束，它留在后台的进程全部跟着没。
云端整台虚拟机就是给这件任务开的，本来就看不到用户的东西；里面照样换成普通用户、单独的网络、一条命令一个进程空间，
这样坏代码绕不开代理，也改不到这几个脚本。
"""
import contextlib
import ctypes
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if __package__:
    from .proxy import SYSTEM_CERTS, Certs, Key, Proxy, serve
else:                       # -I 不会把脚本自己的目录放进搜索路径
    sys.path.insert(0, str(HERE))
    from proxy import SYSTEM_CERTS, Certs, Key, Proxy, serve
DISK_GROWTH, DISK_LEFT = 10 * 2**30, 5 * 2**30      # 一条命令最多让磁盘少这么多；磁盘本来就快满了也停
VM_DISK_LEFT = 200 * 2**20                          # 云端那块盘只有这件任务在用，留够暂停时存盘的就行
FONTS = ("/mnt/c/Windows/Fonts/msyh.ttc",)           # 画图时写中文用的。只挂这一个文件，没有就算了
VM_KEEP, VM_USER, VM_LONGEST = Path("/var/orbit"), 2000, 3600


# ---------------- 系统调用过滤 ----------------
def seccomp() -> bytes:
    """一段 BPF 程序。没有它，沙箱里能经 vsock 连到 Windows，也能用 io_uring 绕开对 socket 的检查。"""
    arch, sock, blocked = {
        "x86_64": (0xC000003E, 41, (165, 166, 155, 246, 320, 175, 313, 176, 248, 249, 250, 298, 304, 308, 321, 323, 425, 426, 427, 428, 429, 430, 431, 432, 442)),
        "aarch64": (0xC00000B7, 198, (40, 39, 41, 104, 294, 105, 273, 106, 217, 218, 219, 241, 265, 268, 280, 282, 425, 426, 427, 428, 429, 430, 431, 432, 442)),
    }[os.uname().machine]       # mount umount2 pivot_root kexec×2 module×3 keyctl×3 perf open_by_handle_at setns bpf userfaultfd io_uring×3 新挂载接口×6
    op = lambda code, k, jt=0, jf=0: struct.pack("HBBI", code, jt, jf, k)
    load, equal, above, ret = 0x20, 0x15, 0x35, 0x06
    deny = lambda errno: op(ret, 0x00050000 | errno)
    out = [op(load, 4), op(equal, arch, 1, 0), op(ret, 0x80000000),         # 换一种架构的调用号来绕：直接杀掉
           op(load, 0), op(above, 0x40000000, 0, 1), deny(38)]
    for n in blocked:
        out += [op(equal, n, 0, 1), deny(38)]
    out += [op(equal, sock, 1, 0), op(ret, 0x7FFF0000), op(load, 16)]
    for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK):
        out += [op(equal, family, 0, 1), op(ret, 0x7FFF0000)]
    return b"".join(out + [deny(97)])


# ---------------- 本机的沙箱 ----------------
def inner_env(run: Path) -> dict:
    """里面的程序看到的环境变量，两边一样。"""
    proxy, certs = "http://127.0.0.1:3128", str(SYSTEM_CERTS)
    env = {"PATH": "/deps/venv/bin:/deps/bin:/orbit/bin:/usr/bin", "HOME": "/home/coder", "USER": "coder", "LANG": "C.UTF-8", "TERM": "dumb", "PYTHONUTF8": "1",
           **dict.fromkeys(("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"), proxy), "no_proxy": "localhost,127.0.0.1",
           "NO_PROXY": "localhost,127.0.0.1", "NODE_USE_ENV_PROXY": "1", "GIT_TERMINAL_PROMPT": "0", "UV_CACHE_DIR": "/deps/cache/uv", "UV_PYTHON_INSTALL_DIR": "/deps/python",
           "UV_PYTHON_INSTALL_MIRROR": "https://github.com/astral-sh/python-build-standalone/releases/download",       # 默认先连它自己的网站，没放行，要等一会儿才换过来
           "VIRTUAL_ENV": "/deps/venv", "PIP_CACHE_DIR": "/deps/cache/pip", "npm_config_cache": "/deps/cache/npm", "npm_config_prefix": "/deps",
           # 有些程序自带一份根证书，不看系统的，得一个个告诉它们
           **dict.fromkeys(("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PIP_CERT", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "GIT_SSL_CAINFO", "CARGO_HTTP_CAINFO", "AWS_CA_BUNDLE"), certs)}
    if (run / "trust.p12").is_file():
        env["JAVA_TOOL_OPTIONS"] = ("-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort=3128 -Djavax.net.ssl.trustStore=/run/orbit/trust.p12 "
                                    "-Djavax.net.ssl.trustStoreType=PKCS12 -Djavax.net.ssl.trustStorePassword=changeit")
        env["MAVEN_ARGS"] = "-Daether.connector.http.useSystemProperties=true -Daether.transport.apache.useSystemProperties=true"        # Maven 不说这一句就不看上面的代理
    return env


def cage(box: Path, deps: Path, run: Path, bundle: Path, env: dict, seccomp_fd: int, inner: list[str]) -> list[str]:
    once = inner == ["once"]        # 跑一段代码的：装好的库是大家共用的，只给读，不然这一段能改坏下一段用的
    see = []
    for src, dst in (("/usr", "/usr"), ("/etc/alternatives", "/etc/alternatives"), ("/etc/ssl", "/etc/ssl"), (str(bundle), str(SYSTEM_CERTS)), ("/etc/ld.so.cache", "/etc/ld.so.cache"),
                     (str(HERE), "/orbit"), (str(HERE / "etc/passwd"), "/etc/passwd"), (str(HERE / "etc/group"), "/etc/group"),
                     (str(HERE / "etc/hosts"), "/etc/hosts"), (str(run), "/run/orbit")):
        see += ["--ro-bind-try", src, dst]
    return ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--uid", "1000", "--gid", "1000", "--hostname", "sandbox",
            "--die-with-parent", "--new-session", "--clearenv", *(x for k, v in env.items() for x in ("--setenv", k, v)),
            *see, "--tmpfs", "/usr/lib/wsl", "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--size", str(2**30), "--tmpfs", "/tmp",
            "--bind", str(box / "ws"), "/ws", "--bind", str(box / "home"), "/home/coder", "--ro-bind" if once else "--bind", str(deps), "/deps",
            *(x for f in FONTS for x in ("--ro-bind-try", f, f"/home/coder/.fonts/{Path(f).name}")), "--chdir", "/ws",
            "--seccomp", str(seccomp_fd), "--", "/usr/bin/python3", "-I", "-S", "/orbit/inside.py", *inner]


def first_line() -> dict:
    """标准输入的第一行。一个字节一个字节地读：后面的要原样留给里面的程序。"""
    line = b""
    while (c := os.read(0, 1)) not in (b"", b"\n"):
        line += c
    return json.loads(line or b"{}")


def run_one(mode: str, keep: Path, certs: Path, disk: Path, left: int, start, longest: float = float("inf")) -> int:
    """跑一条命令，等它结束，写那一行 JSON。keep：放行的网站和密钥的次数记在哪；start(run, bundle, env) 把里面的程序跑起来。"""
    keys = [Key(**k) for k in first_line().get("keys", ())]
    sites, run, full = keep / "sites", Path(tempfile.mkdtemp(prefix="orbit-")), False
    certs = Certs(certs)
    proxy = Proxy(set(sites.read_text().split() if sites.is_file() else ()), certs, keys, keep)
    try:
        bundle = SYSTEM_CERTS
        if mode == "shell":                 # 别的几样不上网
            bundle = certs.ready()
            with contextlib.suppress(OSError):
                shutil.copy(certs.home / "trust.p12", run)
            run.chmod(0o755)
            serve(proxy, str(run / "proxy.sock"))
        child = start(run, bundle, inner_env(run) | {k.name: k.fake for k in keys})
        free = lambda: shutil.disk_usage(disk).free
        before, begun = free(), time.monotonic()
        while True:
            try:
                code = child.wait(1)
                break
            except subprocess.TimeoutExpired:
                full = full or before - free() > DISK_GROWTH or free() < left
                if full or time.monotonic() - begun > longest:
                    child.kill()
    finally:
        shutil.rmtree(run, ignore_errors=True)
    print("\n" + json.dumps({"orbit": 1, "code": code, "denied": proxy.denied, "used": proxy.used(), "spent": sorted(set(proxy.spent)), "full": full}), file=sys.stderr, flush=True)
    return 0


def main(root: str, box: str, deps: str, mode: str) -> int:
    root = Path(root)
    box, deps = root / "boxes" / box, root / "deps" / deps
    for d in (box / "ws", box / "home", deps):
        d.mkdir(parents=True, exist_ok=True)

    def start(run, bundle, env):
        fd, put = os.pipe()
        os.write(put, seccomp())
        os.close(put)
        # env 要清空：--clearenv 只管里面的程序，bwrap 自己是里面的 1 号进程，它的环境变量在 /proc/1/environ 里谁都能读
        child = subprocess.Popen(cage(box, deps, run, bundle, env, fd, [mode]), pass_fds=[fd], stderr=subprocess.STDOUT, env={})
        os.close(fd)
        return child
    try:
        return run_one(mode, box, root / "certs", root, DISK_LEFT, start)
    finally:
        if mode == "once":          # 只用这一次。被强行停掉、没走到这里的，下次顺手删
            for old in (box, *(p for p in box.parent.glob("once-*") if p.stat().st_mtime < time.time() - 86400)):
                shutil.rmtree(old, ignore_errors=True)


# ---------------- 云端的虚拟机 ----------------
def vm(mode: str, given: str) -> int:
    """在虚拟机里当管理员：代理在这边跑，里面的程序进自己的进程空间和网络，只有套接字通出来。"""
    with open(given, "rb") as f:
        os.dup2(f.fileno(), 0)
    os.unlink(given)

    def start(run, bundle, env):
        return subprocess.Popen(["unshare", "--net", "--pid", "--fork", "--kill-child", "--mount-proc", sys.executable, "-I", str(HERE / "outside.py"), "enter", str(run), str(bundle), mode],
                                stderr=subprocess.STDOUT, env=env | {"PATH": env["PATH"].replace(":/usr/bin", ":/usr/local/bin:/usr/bin:/bin")}, cwd="/ws")
    return run_one(mode, VM_KEEP, VM_KEEP / "certs", Path("/ws"), VM_DISK_LEFT, start, VM_LONGEST)


def enter(run: str, bundle: str, mode: str):
    """已经在新的空间里了，还是管理员：挂好要看到的，开本机回环，然后变成普通用户，再也变不回来。"""
    libc = ctypes.CDLL(None, use_errno=True)

    def must(result, what):
        if result != 0:
            sys.exit(f"沙箱没有搭好：{what}（{os.strerror(ctypes.get_errno())}）")
    os.makedirs("/run/orbit", exist_ok=True)
    for src, dst in ((run, "/run/orbit"), (bundle, str(SYSTEM_CERTS))):
        if src != dst:
            must(libc.mount(src.encode(), dst.encode(), None, 4096, None), "mount")              # MS_BIND
    import fcntl
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:         # 新的网络里回环默认是关的
        fcntl.ioctl(s, 0x8914, struct.pack("16sh", b"lo", 1 | 64))      # SIOCSIFFLAGS：IFF_UP | IFF_RUNNING
    must(libc.prctl(38, 1, 0, 0, 0), "no_new_privs")                    # sudo、su 从此都不管用
    if os.getuid() != VM_USER:
        os.setgroups([])
        os.setgid(VM_USER)
        os.setuid(VM_USER)
    code = seccomp()
    program = struct.pack("HP", len(code) // 8, ctypes.addressof(kept := ctypes.create_string_buffer(code)))      # struct sock_fprog
    must(libc.prctl(22, 2, program, 0, 0), "seccomp")                   # PR_SET_SECCOMP：和本机用同一份过滤
    del kept
    os.umask(0o022)
    os.execve(sys.executable, [sys.executable, "-I", "-S", str(HERE / "inside.py"), mode], dict(os.environ))


def halt() -> int:
    """停掉这台机器上正在跑的命令：杀掉 unshare 那一层，它的整个进程空间跟着没。"""
    for p in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            if str(HERE / "outside.py").encode() in (p / "cmdline").read_bytes().split(b"\0") and int(p.name) != os.getpid():
                os.kill(int(p.name), signal.SIGKILL)
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit({"vm": vm, "enter": enter, "halt": halt}.get(sys.argv[1], main)(*sys.argv[2 if sys.argv[1] in ("vm", "enter", "halt") else 1:]))
