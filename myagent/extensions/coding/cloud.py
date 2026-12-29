"""云端沙箱：E2B 上的一台虚拟机（D98 第 3 步）。用户点名才用，用的是他自己的 E2B 密钥。

里面跑的是和本机同一套脚本（linux/）：代理、换成普通用户、一条命令一个空间都一样，所以能做什么、拦什么也一样。外面多一层 E2B 的防火墙，
只放行同一批域名；域名查询也关了，不然能借它把内容带出去，要连的域名写死在 /etc/hosts 里（指到哪个地址都行，它的防火墙按域名找真正的地址）。
用户项目自己的密钥不送上云。

直接调它公开的接口，不装它的 SDK：用得到的只有十来个，httpx 本来就有（openai 带着）。没有命令在跑 IDLE 秒就自己暂停，暂停了不花钱；
网关忽然没了，最多多花这一会儿。那台虚拟机靠标签找回来，不用另外记它的编号：建好了还没来得及记就断掉，也不会留下一台没人管的。
"""
import asyncio
import base64
import contextlib
import json
import secrets
import struct
import time
from pathlib import Path

import httpx

from ...progress import ProgressWatcher
from ...tools import ToolError
from .box import BoxDown, Sandbox, _scripts
from .linux.proxy import SITES

API, INSIDE = "https://api.e2b.app", "https://sandbox.e2b.app"
IDLE = 600                      # 没有命令在跑多久以后自己暂停：模型想一步用不了这么久
RUN, LONGEST = 3600, 3000       # 免费档连续开一小时就会被停。快到了自己先暂停、再接上，重新计时；一条命令也不能超过它
WAITS = (5, 15)
KEPT = 30 * 86400               # 暂停着没人要的留多久。平时用完就删，这个防的是用户卸掉了 Orbit

GONE = "云端的那份副本没有了，可能在 E2B 那边被删了。重新派一件吧，原项目没有动过。"

SETUP = r'''
import json, shutil, subprocess
from pathlib import Path
missing = [n for n in ("unshare", "openssl", "git", "useradd") if not shutil.which(n)]
if not missing:
    for name, text in json.loads(Path("/var/orbit/setup.json").read_text(encoding="utf-8")).items():
        p = Path("/orbit") / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        p.chmod(0o755)
    subprocess.run(["useradd", "-u", "2000", "-m", "-d", "/home/coder", "-s", "/bin/bash", "coder"], capture_output=True)
    for d in ("/ws", "/deps", "/home/coder"):
        Path(d).mkdir(exist_ok=True)
        shutil.chown(d, 2000, 2000)
    Path("/var/orbit").chmod(0o700)
print(json.dumps(missing))
'''
HOSTS = r'''
import sys
from pathlib import Path
hosts, *names = sys.argv[1:]
kept = [ln for ln in Path(hosts).read_text().splitlines() if not ln.endswith("# orbit")]
Path(hosts).write_text("\n".join(kept + [f"1.1.1.1 {n} # orbit" for n in names]) + "\n")
Path("/var/orbit/sites").write_text("\n".join(names))
'''


class CloudBox(Sandbox):
    memory = "512 MB"
    cloud = True

    def __init__(self, id_: str, project: Path, *, key: str, transport=None, clock=time.monotonic):
        super().__init__(id_, project)
        self.key, self.transport, self.clock = key, transport, clock
        self.vm: dict | None = None                 # 连上了才有：{sandboxID, envdAccessToken}
        self.http: httpx.AsyncClient | None = None
        self.since = self.until = 0.0               # 这一段从什么时候开始开着；到什么时候没动静就暂停
        self.open: list[str] | None = None          # 防火墙现在放行的

    # ---------------- 它的两组接口 ----------------
    async def _send(self, method: str, url: str, **kw) -> httpx.Response:
        """发一个请求。网断了一下、它忙不过来这些一时的问题，隔几秒自己再试两次。"""
        self.http = self.http or httpx.AsyncClient(transport=self.transport, timeout=httpx.Timeout(60, connect=20))
        for wait in (*WAITS, None):
            try:
                r, why = await self.http.request(method, url, **kw), ""
            except httpx.HTTPError as e:
                r, why = None, f"连不上 E2B（{type(e).__name__}）"
            if r is not None and r.status_code != 429 and r.status_code < 500:
                return r
            if wait is not None:
                told = r.headers.get("retry-after", "") if r is not None else ""
                await asyncio.sleep(min(int(told), 60) if told.isdigit() else wait)
        raise BoxDown(why or f"E2B 暂时用不了（{r.status_code}）")

    async def _ask(self, method: str, path: str, *, missing=None, **kw):
        """平台的接口。404 时返回 missing。"""
        r = await self._send(method, API + path, headers={"X-API-Key": self.key}, **kw)
        if r.status_code == 404:
            return missing
        if r.status_code in (401, 403):
            raise ToolError("E2B 没有接受：密钥不对，或者账号被停了（额度用完也会这样）。到 e2b.dev 的控制台看一下，密钥在设置的“编码子 agent”里改。")
        if r.status_code >= 400:
            raise ToolError(f"E2B 没有接受（{r.status_code}）：{r.text[:300]}")
        return r.json() if r.content else {}

    def _inside(self) -> dict:
        """虚拟机里那个守护程序的请求头。当管理员：沙箱是我们在里面搭的。"""
        return {"E2b-Sandbox-Id": self.vm["sandboxID"], "E2b-Sandbox-Port": "49983", "X-Access-Token": self.vm.get("envdAccessToken") or "",
                "Authorization": "Basic " + base64.b64encode(b"root:").decode()}

    async def _upload(self, path: str, data: bytes):
        r = await self._send("POST", INSIDE + "/files", params={"path": path, "username": "root"}, files={"file": ("x", data)}, headers=self._inside(), timeout=300)
        if r.status_code != 200:
            raise BoxDown(f"没有传上去（{r.status_code}）：{r.text[:200]}")

    async def _start(self, *argv: str, command: str = "") -> tuple[bytes, bytes, int]:
        """跑一条命令，返回 (标准输出, 标准错误, 退出码)。它的格式：一字节标志 + 四字节长度 + JSON，一段接一段。"""
        ask = json.dumps({"process": {"cmd": argv[0], "args": list(argv[1:])}, "stdin": False}).encode()
        head = {**self._inside(), "Content-Type": "application/connect+json", "Connect-Protocol-Version": "1", "Keepalive-Ping-Interval": "50"}
        got, buf, end, watch = {"stdout": bytearray(), "stderr": bytearray()}, bytearray(), None, ProgressWatcher(command, Path())
        try:
            async with self.http.stream("POST", INSIDE + "/process.Process/Start", content=struct.pack(">BI", 0, len(ask)) + ask, headers=head, timeout=httpx.Timeout(60, read=180)) as r:
                if r.status_code != 200:
                    raise BoxDown(f"E2B 那台机器没有回应（{r.status_code}）：{(await r.aread())[:200].decode('utf-8', 'replace')}")
                async for data in r.aiter_bytes():
                    buf += data
                    while len(buf) >= 5 and len(buf) >= 5 + (n := struct.unpack_from(">BI", buf)[1]):
                        flags, said = buf[0], json.loads(buf[5:5 + n])
                        del buf[:5 + n]
                        if flags & 2:
                            if error := said.get("error"):
                                raise ToolError(f"云端的命令没有跑起来：{str(error.get('message') or error)[:300]}")
                            continue
                        event = said.get("event") or {}
                        for name, text in (event.get("data") or {}).items():
                            if name in got:
                                got[name] += (piece := base64.b64decode(text))
                                watch.feed(piece, name)
                        end = event.get("end", end)
        except httpx.HTTPError as e:
            raise BoxDown(f"和 E2B 断开了（{type(e).__name__}）") from None
        if end is None:
            raise BoxDown("和 E2B 断开了，命令做没做完不知道")
        return bytes(got["stdout"]), bytes(got["stderr"]), int(end.get("exitCode") or 0)

    # ---------------- 开着、暂停 ----------------
    async def _find(self) -> list[dict]:
        return await self._ask("GET", "/v2/sandboxes", params={"metadata": f"orbit={self.id}", "state": "running,paused"}, missing=[])

    async def _connect(self, id_: str):
        path = f"/v2/sandboxes/{id_}/connect"
        try:
            self.vm = await self._ask("POST", path, json={"timeout": IDLE})
        except ToolError as e:
            if "409" not in str(e):
                raise
            self.vm = await self._ask("POST", path, json={"timeout": IDLE, "memory": False})       # 暂停时那台机器已经卡住了：重新开机，盘上的东西还在
        if self.vm is None:
            raise ToolError(GONE)
        self.since, self.open = self.clock(), None
        self.until = self.since + IDLE

    async def _pause(self, id_: str):
        try:
            await self._ask("POST", f"/sandboxes/{id_}/pause", json={})
        except ToolError as e:
            if "409" not in str(e):         # 409：本来就暂停着
                raise

    async def _awake(self, seconds: float) -> bool:
        """接下来要用这么多秒：没连上的连上，快满一小时的先歇一下。返回有没有这台机器。"""
        if self.vm is None:
            if not (found := await self._find()):
                return False
            if found[0].get("state") == "running":      # 上次没来得及暂停，不知道开了多久
                await self._pause(found[0]["sandboxID"])
            await self._connect(found[0]["sandboxID"])
        elif self.clock() - self.since + seconds + 60 > RUN or self.clock() > self.until - 30:         # 后一种：太久没动静，它自己暂停了
            await self._pause(self.vm["sandboxID"])
            await self._connect(self.vm["sandboxID"])
        if self.until - self.clock() < seconds + 60:
            left = int(min(seconds + IDLE, RUN - (self.clock() - self.since)))
            await self._ask("POST", f"/sandboxes/{self.vm['sandboxID']}/timeout", json={"timeout": left})
            self.until = self.clock() + left
        return True

    async def _call(self, mode, stdin, timeout=300, command=""):
        timeout = min(timeout, LONGEST)
        if not await self._awake(timeout):
            raise ToolError(GONE)
        given, done = f"/var/orbit/in/{secrets.token_hex(8)}", False
        try:
            await self._upload(given, b"{}\n" + stdin)          # 第一行是密钥，云端从来没有
            async with asyncio.timeout(timeout):
                got = await self._start("python3", "-I", "/orbit/outside.py", "vm", mode, given, command=command)
            done = True
        except TimeoutError:
            raise ToolError(f"命令超时（{timeout}s）。长任务请加大 timeout 或放到后台") from None
        except BoxDown:
            self.vm = None                  # 说不定是它自己暂停了：下次重新找、重新连
            raise
        finally:
            if not done:                    # 超时、断开、用户叫停：里面的也要停。停不成也别盖掉原来的原因，下次接上时会再停一遍
                with contextlib.suppress(BoxDown, ToolError, TimeoutError):
                    await asyncio.wait_for(self.stop(), 15)
        return self._told(*got)

    # ---------------- 和本机那份一样的几样 ----------------
    @staticmethod
    def _network(sites: list[str]) -> dict:
        return {"allowOut": sites, "denyOut": ["0.0.0.0/0"], "dnsServers": []}

    async def put(self, data: bytes):
        if not await self._awake(60):
            self.vm = await self._ask("POST", "/v2/sandboxes", json={
                "templateID": "base", "timeout": IDLE, "autoPause": True, "pausedRetentionSeconds": KEPT, "metadata": {"orbit": self.id},
                "network": {**self._network(sorted(SITES)), "allowPublicTraffic": False}})
            if self.vm is None:
                raise ToolError("E2B 上没有默认的那个虚拟机模板")
            self.since, self.open = self.clock(), None
            self.until = self.since + IDLE
        await self._upload("/var/orbit/setup.json", json.dumps({n: t for n, t in _scripts().items() if not n.startswith("etc/")}).encode())
        out, err, code = await self._start("python3", "-I", "-c", SETUP)
        if code or (missing := json.loads(out or b"[]")):
            raise ToolError(f"云端的沙箱没有搭好：{'缺 ' + '、'.join(missing) if not code else err.decode('utf-8', 'replace')[-300:]}")
        await super().put(data)

    async def allow(self, sites):
        wanted = sorted(SITES | set(sites))
        if not await self._awake(60):
            raise ToolError(GONE)
        if self.open == wanted:
            return
        await self._ask("PUT", f"/sandboxes/{self.vm['sandboxID']}/network", json=self._network(wanted))
        out, err, code = await self._start("python3", "-I", "-c", HOSTS, "/etc/hosts", *wanted)
        if code:
            raise ToolError(f"没有放行成：{err.decode('utf-8', 'replace')[-300:]}")
        self.open = wanted

    async def stop(self):
        if await self._awake(60):
            await self._start("python3", "-I", "/orbit/outside.py", "halt")

    async def rest(self):
        if self.vm is not None:
            vm, self.vm = self.vm, None
            await self._pause(vm["sandboxID"])
        await self._close()

    async def drop(self):
        self.vm = None
        for one in await self._find():
            await self._ask("DELETE", f"/sandboxes/{one['sandboxID']}")
        await self._close()

    async def _close(self):
        if self.http is not None:
            http, self.http = self.http, None
            await http.aclose()
