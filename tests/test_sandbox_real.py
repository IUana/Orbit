"""真的在 WSL 里起沙箱（D98）。没装 WSL 或 bubblewrap 的电脑上跳过；不联网，用单独的目录，跑完删掉。约 5 秒。"""
import asyncio
import base64
import io
import json
import shutil
import struct
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from myagent.extensions.coding import box as B
from myagent.extensions.coding import merge
from myagent.extensions.coding.cloud import CloudBox
from myagent.extensions.coding.pack import digest
from myagent.tools import ToolError

ROOT = ".orbit-sandbox-test"


def usable() -> bool:
    if not shutil.which("wsl.exe"):
        return False
    try:
        asyncio.run(B.ready(ROOT))
        return True
    except ToolError:
        return False


pytestmark = pytest.mark.skipif(not usable(), reason="没有 WSL 或 bubblewrap")
TREE = {"a.py": b"print('hi')\r\n", "keep.txt": b"keep", "gone.txt": b"gone"}


def sent() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in TREE.items():
            z.writestr(n, d)
    return buf.getvalue()


@pytest.fixture(scope="module")
def box():
    b = B.Box("test-real", Path("C:/x/demo"), root=ROOT)
    asyncio.run(b.put(sent()))
    yield b
    asyncio.run(b.drop())
    subprocess.run(["wsl.exe", "--exec", "bash", "-c", f"rm -rf ~/{ROOT}"], capture_output=True)


def sh(box, command, timeout=30):
    return asyncio.run(box.shell(command, timeout))


def test_it_sees_only_its_own_copy(box):
    out = sh(box, "ls /ws; ls /home; ls -d /mnt /root /run/WSL /init /run/user 2>&1; id -u; cat /proc/1/environ; ls /usr/lib/wsl")
    assert out.startswith("a.py\ngone.txt\nkeep.txt\ncoder\n") and out.count("cannot access") == 5 and "PATH=" not in out and "[exit code" in out


def once(code, tree=None, timeout=20, need=""):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in (tree or {}).items():
            z.writestr(n, d)
    b = B.Box("once-test", Path("run-code"), root=ROOT)
    told, data = asyncio.run(b.once(code, buf.getvalue(), timeout, need))
    return told, data


def test_a_snippet_has_no_network_at_all(box):
    """跑一段代码的那种：软件包站也不通，看不到别的沙箱，装好的库改不了，跑完就没了。"""
    told, data = once("""
import os, socket, urllib.request
for u in ("https://pypi.org/simple/", "https://github.com", "http://127.0.0.1:3128"):
    try: urllib.request.urlopen(u, timeout=3); print("REACHED", u)
    except OSError as e: print("no")
for family, where in ((40, (2, 50000)), (2, ("1.1.1.1", 443))):
    try: s = socket.socket(family, socket.SOCK_STREAM); s.settimeout(3); s.connect(where); print("REACHED", where)
    except OSError as e: print("no")
print(sorted(os.listdir("/ws")), os.path.exists("/run/orbit/proxy.sock"), os.listdir("/home"), os.path.exists("/mnt"))
for p in ("/deps/x", "/orbit/x", "/usr/x"):
    try: open(p, "w"); print("WROTE", p)
    except OSError: print("no")
print(sum(int(x) for x in open("数.txt")))
os.makedirs("out", exist_ok=True); open("out/新的.txt", "w").write("好"); os.symlink("/etc/passwd", "偷.txt")
""", {"数.txt": "1\n2\n"})
    assert told["code"] == 0 and "REACHED" not in told["text"] and "WROTE" not in told["text"] and told["text"].count("no\n") == 8, told["text"]
    assert "['数.txt'] False ['coder'] False\n" in told["text"] and "\n3\n" in told["text"]
    assert zipfile.ZipFile(io.BytesIO(data)).namelist() == ["out/新的.txt"] and told["skipped"] == {"偷.txt": "是链接"}
    assert sh(box, "ls /ws").startswith("a.py\n")                        # 别的沙箱没受影响
    left = subprocess.run(["wsl.exe", "--exec", "bash", "-c", f"ls ~/{ROOT}/boxes"], capture_output=True, text=True).stdout
    assert "once-test" not in left and "test-real" in left


def test_a_snippet_stops_in_time_and_asks_for_its_libraries(box):
    told, _ = once("print('先说一句', flush=True)\nimport subprocess\nsubprocess.Popen(['sleep', '99'])\nwhile True: pass", timeout=2)
    assert told["code"] is None and told["text"] == "先说一句\n"
    assert subprocess.run(["wsl.exe", "--exec", "pgrep", "-fx", "sleep 99"], capture_output=True).stdout == b""
    assert once("print(1)", need="1 numpy") == ({"install": True}, b"")                 # 没装好就不跑，让外面先装
    told, _ = once("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
    assert told["code"] == -9


def test_no_way_out_but_the_proxy(box):
    out = sh(box, """python3 - <<'P'
import ctypes, socket
for family, where in ((40, (2, 50000)), (2, ("1.1.1.1", 443)), (2, ("127.0.0.1", 22))):
    try:
        s = socket.socket(family, socket.SOCK_STREAM); s.settimeout(3); s.connect(where); print("REACHED", where)
    except OSError as e: print("no", e.errno)
libc = ctypes.CDLL(None, use_errno=True)
for nr in (425, 321, 165, 272):      # io_uring、bpf、mount、unshare（新的用户空间）
    print("call", nr, libc.syscall(nr, 0x10000000, 0, 0, 0, 0))
P""")
    assert "REACHED" not in out and out.count("no ") == 3 and out.count(" -1\n") == 4, out
    out = sh(box, "curl -sS -m 5 https://example.invalid; curl -sS -m 5 https://127.0.0.1; true")
    assert box.denied == ["example.invalid"] and "403" in out                 # 本机地址不走代理，连的是沙箱自己


def test_a_site_opens_only_after_it_is_allowed(box):
    asyncio.run(box.allow({"example.invalid"}))
    sh(box, "curl -sS -m 5 https://example.invalid; true")
    assert box.denied == []                                                 # 放行了：代理去解析它，没有这个域名才失败
    asyncio.run(box.allow(set()))
    sh(box, "echo pypi.org > /ws/sites; curl -sS -m 5 https://example.invalid; rm /ws/sites; true")
    assert box.denied == ["example.invalid"]


def test_nothing_outlives_the_command_and_timeouts_really_stop_it(box):
    sh(box, "(setsid sh -c 'sleep 1; touch /ws/late' &) ; exit 0")
    start = time.time()
    with pytest.raises(ToolError, match="超时"):
        sh(box, "(sleep 3; touch /ws/late2) & sleep 30", 1)
    assert time.time() - start < 10
    time.sleep(2.5)
    assert "late" not in sh(box, "ls /ws")


def test_a_failing_test_is_not_hidden_by_a_pipe(box):
    assert "[exit code 1]" in sh(box, "python3 -c 'import sys; print(\"1 failed\"); sys.exit(1)' | tail -3")
    out = sh(box, "python3 -c 'x = bytearray(6 * 2**30)'")
    assert "[exit code 137]" in out and "4G" in out


def test_too_much_disk_stops_the_command(box):
    """上限改小了跑真的 outside.py：不在用户的磁盘上写 10 GB。"""
    where = asyncio.run(B.ready(ROOT))
    code = (f"import sys; sys.path.insert(0, {where['bin']!r}); import outside; outside.DISK_GROWTH = 50 * 2**20; "
            f"outside.main({where['root']!r}, 'test-real', 'demo', 'shell')")
    r = subprocess.run(["wsl.exe", "--exec", "python3", "-c", code], input=b"{}\nhead -c 300M /dev/urandom > /home/coder/big; sleep 20", capture_output=True, timeout=60)
    assert json.loads(r.stderr.decode().strip().splitlines()[-1])["full"] is True
    sh(box, "rm -f /home/coder/big")


def test_files_and_changes_round_trip(box):
    asyncio.run(box.tool("edit_file", {"path": "a.py", "old_text": "hi", "new_text": "你好"}))
    with pytest.raises(ToolError, match="工作区之外"):
        asyncio.run(box.tool("read_file", {"path": "../etc/passwd"}))
    sh(box, "rm gone.txt; ln -s /etc/passwd ln; mkdir -p node_modules/x && echo 1 > node_modules/x/i.js; echo n > 'new file.txt'; printf x > 'a\\b'")
    told, data = asyncio.run(box.changes({n: digest(d) for n, d in TREE.items()}))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        got = {n: z.read(n) for n in z.namelist()}
    assert got["a.py"] == "print('你好')\r\n".encode() and got["new file.txt"] == b"n\n" and len(got) == 3              # 第三个是 a\\b
    changes, skipped = merge.collect(sent(), data, told, {})
    assert [c.path for c in changes] == ["a.py", "gone.txt", "new file.txt"] and set(skipped) == {"ln", "a\\b"}
    assert told["deleted"] == ["gone.txt"] and told["skipped"] == {"ln": "是链接"}


def test_a_missing_piece_is_said_plainly(monkeypatch):
    monkeypatch.setattr(B, "SETUP", B.SETUP.replace('"bwrap"', '"bwrap-not-here"'))
    with pytest.raises(ToolError, match="WSL 里缺 bwrap-not-here.*没有改成直接在电脑上跑"):
        asyncio.run(B.ready(ROOT))


# ---------------- 代理：真的证书、真的 https，对面是本机起的假网站 ----------------
@pytest.fixture(scope="module")
def said():
    here = "/mnt/" + str(Path(__file__).resolve().parent.parent).replace("\\", "/").replace(":", "", 1).replace("C", "c", 1)
    r = subprocess.run(["wsl.exe", "--exec", "bash", "-c", 'd=$(mktemp -d); python3 -I "$1/tests/sandbox_proxy_check.py" "$1/myagent/extensions/coding/linux" "$d"; rm -rf "$d"', "x", here],
                       capture_output=True, timeout=90)
    return json.loads(r.stdout.decode().strip().splitlines()[-1])


def test_the_proxy_reads_every_request(said):
    ok = lambda name: "200" in said[name][0][:20] and len(said[name][1]) == 1
    blocked = lambda name: " 200" not in said[name][0][:20] and not said[name][1]           # 假网站一个字都没收到
    for name in ("下载", "clone", "Go", "Go 校验", "放行的站能发", "一直到断开"):
        assert ok(name), (name, said[name])
    for name in ("上传", "push 1", "push 2", "push 3", "push 4", "发包", "别的 Host", "两个 Host", "Go 借道", "Go 借道 2", "Go 借道 3", "两种长度", "藏一个", "换个名字", "没放行"):
        assert blocked(name), (name, said[name])
    assert "Authorization" not in said["下载"][1][0] and "Cookie" not in said["下载"][1][0] and "Cookie: a=b" in said["放行的站能发"][1][0]
    rest, seen, _ = said["连着用"]
    assert seen == 3 and "403" in rest and "/after" not in rest                             # 一条连接里夹的第四个不许发，后面的也不再接
    assert said["证书合规"].strip().endswith("OK")


def test_the_proxy_swaps_the_key_only_for_its_own_site(said):
    real, fake = "sk-test-real-0123456789a", "sk-test-rXYZ-9876543210f"
    for name in ("密钥 头", "密钥 头 2", "密钥 地址", "密钥 第六次"):
        assert real in said[name][1][0] and fake not in said[name][1][0], name
    assert fake not in said["密钥 Basic"][1][0] and "dXNlcjpz" in said["密钥 Basic"][1][0]
    for name in ("密钥 夹带", "密钥 别的站"):
        assert real not in said[name][1][0], name
    assert not [n for n, v in said.items() if n.startswith("密钥") and real in v[0]]          # 对方写回来的也换掉了
    assert said["次数"] == [{"MY_KEY": 6}, ["MY_KEY"]] and not said["密钥 第七次"][1]


# ---------------- 云端那一半：拿 bubblewrap 假装一台虚拟机，里面跑真的脚本 ----------------
VM = r"""
d=~/%s-vm; mkdir -p $d/{etc,orbit,ws,deps,home,var}
[ -e $d/etc/ssl ] || cp -a /etc/{ssl,alternatives,ld.so.cache,passwd,group,hosts} $d/etc/
exec bwrap --unshare-all --unshare-user --uid 0 --gid 0 --cap-add ALL --die-with-parent --proc /proc --dev /dev --tmpfs /tmp --tmpfs /run \
  --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/sbin /sbin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --bind $d/etc /etc --bind $d/orbit /orbit --bind $d/ws /ws --bind $d/deps /deps --bind $d/home /home --bind $d/var /var/orbit -- "$@"
""" % ROOT


def in_vm(*argv, given=b"", timeout=60):
    return subprocess.run(["wsl.exe", "--cd", "~", "--exec", "bash", "-c", VM, "vm", *argv], input=given, capture_output=True, timeout=timeout)


@pytest.fixture(scope="module")
def vm():
    """真的 CloudBox，对面的 E2B 是假的，但命令真的在上面那台“虚拟机”里跑。没有真的管理员权限，换成普通用户那一步测不了。"""
    import httpx

    from test_sandbox_cloud import KEY, E2B
    root = lambda text: text.replace('"2000"', '"0"').replace("2000, 2000", "0, 0")

    class Real(E2B):
        async def _inside(self, r, path, body):
            if path == "/files":
                text = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
                if r.url.params["path"].endswith("setup.json"):
                    text = text.replace(b'/var/orbit\\"), 2000, 3600', b'/var/orbit\\"), 0, 3600')
                put = await asyncio.to_thread(in_vm, "sh", "-c", 'mkdir -p "$(dirname "$1")" && cat > "$1"', "x", r.url.params["path"], given=text)
                assert put.returncode == 0, put.stderr
                return httpx.Response(200, json=[])
            return await super()._inside(r, path, body)

        async def _run(self, vm, args):
            frame = lambda said, flags=0: struct.pack(">BI", flags, len(b := json.dumps(said).encode())) + b
            r = await asyncio.to_thread(in_vm, "python3", *map(root, args))
            for name, out in (("stdout", r.stdout), ("stderr", r.stderr)):
                yield frame({"event": {"data": {name: base64.b64encode(out).decode()}}})
            yield frame({"event": {"end": {"exitCode": r.returncode, "exited": True}}}) + frame({}, 2)
    e2b = Real(Path("unused"))
    box = CloudBox("cloud-real", Path("C:/x/demo"), key=KEY, transport=httpx.MockTransport(e2b))
    asyncio.run(use(box, lambda: box.put(sent())))
    yield box
    subprocess.run(["wsl.exe", "--exec", "bash", "-c", f"chmod -R u+rwX ~/{ROOT}-vm; rm -rf ~/{ROOT}-vm"], capture_output=True)


async def use(box, *steps):
    """一个事件循环里做完，http 连接跟着收掉。"""
    out = [await s() for s in steps]
    await box._close()
    return out[-1]


def test_the_cloud_half_really_runs(vm):
    go = lambda *steps: asyncio.run(use(vm, *steps))
    out = go(lambda: vm.shell("ls /ws; python3 -c 'print(6*7)'; ls /var/orbit; ip link 2>/dev/null | grep -c UP; ps ax | wc -l; echo $https_proxy; exit 3"))
    assert out.startswith("a.py\ngone.txt\nkeep.txt\n42\n") and "http://127.0.0.1:3128" in out and "[exit code 3]" in out
    go(lambda: vm.tool("edit_file", {"path": "a.py", "old_text": "hi", "new_text": "你好"}))
    told, data = go(lambda: vm.shell("rm gone.txt"), lambda: vm.changes({n: digest(d) for n, d in TREE.items()}))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.namelist() == ["a.py"] and told["deleted"] == ["gone.txt"]


def test_the_cloud_half_has_the_same_walls(vm):
    out = asyncio.run(use(vm, lambda: vm.shell("""python3 - <<'P'
import ctypes, socket
for family, where in ((40, (2, 50000)), (2, ("1.1.1.1", 443)), (2, ("127.0.0.1", 49983))):
    try:
        s = socket.socket(family, socket.SOCK_STREAM); s.settimeout(3); s.connect(where); print("REACHED", where)
    except OSError as e: print("no", e.errno)
libc = ctypes.CDLL(None, use_errno=True)
for nr in (425, 321, 165): print("call", nr, libc.syscall(nr, 0, 0, 0, 0, 0))
print(open("/proc/self/status").read().split("NoNewPrivs:")[1].split()[0])
P
curl -sS -m 5 https://example.invalid; (setsid sleep 97 &); true""")))
    assert "REACHED" not in out and out.count("no ") == 3 and out.count(" -1\n") == 3 and "\n1\n" in out and vm.denied == ["example.invalid"], out


def test_halting_the_cloud_half_leaves_nothing_behind(vm):
    r = in_vm("sh", "-c", """printf '{}\nsleep 98; touch /ws/late' > /var/orbit/x
python3 -I /orbit/outside.py vm shell /var/orbit/x >/dev/null 2>&1 & sleep 2; pgrep -xc sleep; python3 -I /orbit/outside.py halt; sleep 0.5; pgrep -xc sleep; ls /ws""")
    assert r.stdout.decode().split() == ["1", "0", "a.py", "keep.txt"], r.stdout + r.stderr
