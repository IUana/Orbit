"""D98 第 3 步：编码放到云端的虚拟机里做。这里的 E2B 是假的，按它公开的接口文档应答，不联网、不花钱。

它还管着真的那套规矩：没动静就自己暂停、连续开满一小时就停。里面那套脚本（linux/outside.py 的云端那一半）在 tests/test_sandbox_real.py 里真的跑。
"""
import asyncio
import base64
import json
import struct
import zipfile
from functools import partial
from pathlib import Path

import httpx
import pytest

from helpers import FakeBox, call
from myagent.extensions.coding import CLOUD, NOT_CLOUD, cloud
from myagent.extensions.coding.box import BoxDown
from myagent.extensions.coding.cloud import CloudBox
from myagent.extensions.coding.linux.proxy import SITES
from myagent.tools import ToolError, make_tools
from test_sandbox import FIX, KEYED, WEATHER, desk, hear, press, told_model, zipped

KEY = "e2b_0123456789abcdef"            # 编的


class E2B:
    """假的 E2B：一台虚拟机 = 一份目录 + 开没开着。now 是它的钟，测试自己拨。"""

    def __init__(self, home: Path):
        self.home, self.vms, self.now, self.log, self.bodies, self.fail = home, {}, 0.0, [], [], []
        self.hold = None                # 有的话，跑命令时停在这里

    def make(self, project="proj", id_="cloud-abc123"):
        return CloudBox(id_, Path("C:/x") / project, key=KEY, transport=httpx.MockTransport(self), clock=lambda: self.now)

    def _tick(self):
        for vm in self.vms.values():
            if vm["state"] == "running" and self.now >= vm["until"]:
                vm["state"] = "paused"
            assert vm["state"] == "paused" or self.now - vm["since"] <= 3600, "连续开过了一小时"

    async def __call__(self, r: httpx.Request) -> httpx.Response:
        self._tick()
        self.bodies.append(r.content)
        if self.fail:
            what = self.fail.pop(0)
            if isinstance(what, Exception):
                raise what
            return what
        path, body = r.url.path, r.content
        if r.url.host == "sandbox.e2b.app":
            return await self._inside(r, path, body)
        assert r.url.host == "api.e2b.app"
        if r.headers.get("x-api-key") != KEY:
            return httpx.Response(401, json={"code": 401, "message": "invalid key"})
        self.log.append((r.method, path.removeprefix("/v2").split("/")[-1] if path.count("/") > 2 and not path.startswith("/v2/sandboxes/vm") or path.count("/") > 3 else path))
        if path == "/v2/sandboxes" and r.method == "GET":
            tag = r.url.params["metadata"].partition("=")[2]
            assert r.url.params["state"] == "running,paused"
            return httpx.Response(200, json=[{"sandboxID": i, "state": v["state"], "metadata": v["made"]["metadata"]} for i, v in self.vms.items() if v["made"]["metadata"]["orbit"] == tag])
        if path == "/v2/sandboxes":
            made, id_ = json.loads(body), f"vm{len(self.vms) + 1}"
            self.vms[id_] = {"made": made, "network": made["network"], "state": "running", "since": self.now, "until": self.now + made["timeout"], "files": {}, "dir": self.home / id_, "hosts": []}
            return httpx.Response(201, json={"sandboxID": id_, "envdAccessToken": f"token-{id_}", "envdVersion": "0.6.0"})
        id_ = next(p for p in path.split("/") if p.startswith("vm"))
        if (vm := self.vms.get(id_)) is None:
            return httpx.Response(404, json={"code": 404, "message": "not found"})
        what = path.rsplit("/", 1)[-1]
        if r.method == "DELETE":
            del self.vms[id_]
        elif what == "pause":
            if vm["state"] == "paused":
                return httpx.Response(409, json={"code": 409, "message": "already paused"})
            vm["state"] = "paused"
        elif what == "connect":
            assert path.startswith("/v2/")
            if vm["state"] == "paused":
                vm |= {"state": "running", "since": self.now, "until": self.now}
            vm["until"] = max(vm["until"], self.now + json.loads(body)["timeout"])
            return httpx.Response(200, json={"sandboxID": id_, "envdAccessToken": f"token-{id_}"})
        elif vm["state"] != "running":
            return httpx.Response(409, json={"code": 409, "message": "paused"})
        elif what == "timeout":
            vm["until"] = self.now + json.loads(body)["timeout"]
        elif what == "network":
            vm["network"] = json.loads(body)
        else:
            raise AssertionError(path)
        return httpx.Response(204)

    async def _inside(self, r, path, body):
        id_ = r.headers["e2b-sandbox-id"]
        vm = self.vms.get(id_)
        if vm is None or vm["state"] != "running":
            return httpx.Response(502, json={"sandboxId": id_, "message": "The sandbox was not found", "code": 502})
        assert r.headers["x-access-token"] == f"token-{id_}" and r.headers["e2b-sandbox-port"] == "49983" and "x-api-key" not in r.headers
        assert base64.b64decode(r.headers["authorization"].split()[1]) == b"root:"
        if path == "/files":
            vm["files"][r.url.params["path"]] = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            return httpx.Response(200, json=[{"path": r.url.params["path"], "name": "x", "type": "file"}])
        assert path == "/process.Process/Start" and r.headers["content-type"] == "application/connect+json"
        flags, size = struct.unpack_from(">BI", body)
        asked = json.loads(body[5:])
        assert flags == 0 and size == len(body) - 5 and asked["stdin"] is False and asked["process"]["cmd"] == "python3"
        return httpx.Response(200, stream=Words(self._run(vm, asked["process"]["args"])))

    async def _run(self, vm, args):
        frame = lambda said, flags=0: struct.pack(">BI", flags, len(b := json.dumps(said).encode())) + b
        out, err, code = b"", b"", 0
        yield frame({"event": {"start": {"pid": 7}}}) + frame({"event": {"keepalive": {}}})
        if args[1:3] == ["/orbit/outside.py", "vm"]:
            self.log.append(("run", args[3]))
            if self.hold:
                self.hold["at"].set()
                await self.hold["go"].wait()
            first, given = vm["files"].pop(args[4]).split(b"\n", 1)
            assert first == b"{}"                                   # 密钥那一行，云端永远是空的
            out, code = await self.do(vm, args[3], given)
            err = b"noise\n" + json.dumps({"orbit": 1, "code": code, "denied": [], "used": {}, "spent": [], "full": False}).encode()
            code = 0
        elif args[1:3] == ["/orbit/outside.py", "halt"]:
            self.log.append(("run", "halt"))
        elif args[2] == cloud.SETUP:
            assert "outside.py" in json.loads(vm["files"]["/var/orbit/setup.json"])
            out = b"[]\n"
        else:
            assert args[2] == cloud.HOSTS and args[3] == "/etc/hosts"
            vm["hosts"] = args[4:]
        sent = b"".join(frame({"event": {"data": {"stdout": base64.b64encode(out[i:i + 1000]).decode()}}}) for i in range(0, len(out), 1000))
        sent += frame({"event": {"data": {"stderr": base64.b64encode(err).decode()}}}) + frame({"event": {"end": {"exited": True, "status": "exit", **({"exitCode": code} if code else {})}}}) + frame({}, 2)
        for i in range(0, len(sent), 777):                          # 故意不按一段一段地给
            yield sent[i:i + 777]

    async def do(self, vm, mode, given):
        box = FakeBox(vm["dir"].name, None, home=self.home)
        inside = box._in()
        if mode == "unpack":
            return str(inside.put(given)).encode(), 0
        if mode == "shell":
            return b"3 passed in 0.01s\n", 0
        if mode == "changes":
            told, data = inside.changed(json.loads(given))
            head = json.dumps(told).encode()
            return len(head).to_bytes(8, "big") + head + data, 0
        req = json.loads(given)
        try:
            res = {"ok": True, "text": await make_tools(box.dir)[req["name"]].call(**req["args"])}
        except ToolError as e:
            res = {"ok": False, "text": str(e)}
        return json.dumps(res).encode(), 0


class Words(httpx.AsyncByteStream):
    def __init__(self, it):
        self.it = it

    async def __aiter__(self):
        async for x in self.it:
            yield x


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(cloud, "WAITS", (0, 0))


@pytest.fixture
def e2b(tmp_path):
    return E2B(tmp_path / "e2b")


def in_cloud(tmp_path, e2b, coder, **kw):
    out = desk(tmp_path, coder, first={"where": "cloud"}, ext={"E2B_API_KEY": KEY}, **kw)
    out[2].make_cloud = partial(CloudBox, key=KEY, transport=httpx.MockTransport(e2b), clock=lambda: e2b.now)
    return out


# ---------------- 从派出去到合回来 ----------------
def test_a_job_in_the_cloud_from_start_to_merge(tmp_path, e2b):
    gw, ws, work, ch, llm, *_ = in_cloud(tmp_path, e2b, FIX, tree=KEYED)
    asyncio.run(hear(gw, "修一下 add，放到云端跑"))
    (req,) = ch.asked
    assert "传到 E2B 的服务器上" in req.summary and "扣你的 E2B 额度" in req.summary and "没有带进去" not in req.summary.split("项目：")[0]
    (vm,) = e2b.vms.values()
    made = vm["made"]
    assert made["network"] == {"allowOut": sorted(SITES), "denyOut": ["0.0.0.0/0"], "dnsServers": [], "allowPublicTraffic": False} and made["autoPause"] is True and made["timeout"] == 600
    assert vm["state"] == "paused" and vm["hosts"] == sorted(SITES) and not [f for f in vm["files"] if "/in/" in f]
    job = work.jobs.get(1)
    assert job["state"] == "ready" and job["cloud"] and "云端" in str(ch.cards) and "a - b" in (ws / "calc.py").read_text()
    # 项目的密钥：没传上去，也没有申请用它的工具
    assert WEATHER.encode() not in b"".join(e2b.bodies) and "不送上云端" in str(llm.seen) and "use_key" not in str(llm.seen)
    assert KEY not in str(llm.seen) + str(ch.cards) + "".join(p.read_text(encoding="utf-8", errors="replace") for p in work.logs.rglob("*.jsonl"))
    assert "合进" in str(press(gw, ch.cards[-1], "merge")) and "a + b" in (ws / "calc.py").read_text()

    async def later():
        await work._drop_box(job["box"], job["workspace"])
    asyncio.run(later())
    assert not e2b.vms


def test_only_when_the_user_names_it(tmp_path, e2b):
    gw, ws, work, ch, llm, *_ = in_cloud(tmp_path, e2b, FIX)
    asyncio.run(hear(gw))
    assert "用户没有说过要放到云端跑" in told_model(llm) and not e2b.bodies and not work.jobs.list("queued", "ready")
    (tmp_path / "b").mkdir()
    gw, ws, work, ch, llm, *_ = desk(tmp_path / "b", FIX, first={"where": "cloud"})
    before = (ws / "calc.py").read_bytes()
    asyncio.run(hear(gw, "用 E2B 跑，修一下 add"))
    assert "还没有填 E2B 的密钥" in told_model(llm) and "没有改到别的地方跑" in told_model(llm) and not work.jobs.list("queued", "ready") and (ws / "calc.py").read_bytes() == before
    yes = lambda t: bool(CLOUD.search(t)) and not NOT_CLOUD.search(t)
    for t in ("放到云端跑", "在云端修一下 add", "丢到 E2B 上做", "用云沙箱", "这件送上云端"):
        assert yes(t), t
    for t in ("不要放到云端", "别用 E2B", "不用上云端了", "修一下云服务的接口", "云端同步那个 bug 修一下", "把 cloud.py 改一下"):
        assert not yes(t), t


def test_changing_it_again_uses_the_same_machine(tmp_path, e2b):
    gw, ws, work, ch, llm, clock, steps = in_cloud(tmp_path, e2b, [*FIX, {"tool_calls": [call("1", "write_file", path="new.py", content="1\n")]}, {"content": "加好了"}])
    asyncio.run(hear(gw, "修一下 add，放到云端跑"))
    llm.script, old = (lambda m, old=llm.script: {"tool_calls": [call("m", "delegate_coding", task="再加一个文件", workspace=str(ws), job=1)]}
                       if "coding agent" not in m[0]["content"] and m[-1]["role"] != "tool" else old(m)), None
    asyncio.run(hear(gw, "再加一个文件"))
    assert len(e2b.vms) == 1 and work.jobs.get(1)["rev"] == 2 and "new.py" in str(ch.cards[-1]) and "calc.py" in str(ch.cards[-1])


# ---------------- 开着、暂停、断开 ----------------
def test_a_long_job_is_paused_before_the_hour_is_up(e2b):
    async def go():
        box = e2b.make()
        await box.put(zipped({"a.py": "1"}))
        await box.allow({"data.example.com"})
        for _ in range(6):
            await box.shell("make", 3000)
            e2b.now += 2900                     # 超过一小时没歇过的话，假 E2B 会报错
            e2b._tick()
        assert e2b.vms["vm1"]["network"]["allowOut"] == sorted(SITES | {"data.example.com"})
        await box.rest()
        assert e2b.vms["vm1"]["state"] == "paused"
        assert "3 passed" in await box.shell("make")         # 歇过也接得上
        await box.drop()
    asyncio.run(go())
    assert not e2b.vms


def test_a_new_gateway_finds_the_same_machine(e2b):
    async def go():
        await e2b.make().put(zipped({"a.py": "print(1)\n"}))                 # 然后网关没了
        e2b.now += 60
        box = e2b.make()
        await box.stop()
        assert ("run", "halt") in e2b.log and [w for m, w in e2b.log if w in ("pause", "connect")] == ["pause", "connect"]     # 不知道开了多久：先歇一下，重新计时
        assert "print(1)" in await box.tool("read_file", {"path": "a.py"}) and len(e2b.vms) == 1
        e2b.now += 700                                      # 太久没动静，它自己暂停了
        assert "3 passed" in await box.shell("ls")
        e2b.vms["vm1"]["state"] = "paused"                  # 说不清什么时候停的，网关以为还开着
        with pytest.raises(BoxDown):
            await box.shell("ls")
        assert "3 passed" in await box.shell("ls")
        other = e2b.make(id_="cloud-other1")
        with pytest.raises(ToolError, match="没有了.*重新派一件"):
            await other.allow(set())
        await other.stop()
    asyncio.run(go())


def test_a_broken_line_stops_the_command_and_can_go_on(e2b):
    async def go():
        box = e2b.make()
        await box.put(zipped({"a.py": "1"}))
        e2b.hold = {"at": asyncio.Event(), "go": asyncio.Event()}
        with pytest.raises(ToolError, match="超时"):
            await box.shell("sleep 99", 1)
        assert e2b.log[-1] == ("run", "halt")
        e2b.hold["at"].clear()
        task = asyncio.create_task(box.shell("sleep 99"))    # 用户叫停
        await e2b.hold["at"].wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert e2b.log[-1] == ("run", "halt")
        e2b.hold = None
        e2b.fail = [httpx.ConnectError("x"), httpx.Response(503), httpx.Response(429, headers={"retry-after": "0"})]
        with pytest.raises(BoxDown, match="429"):
            await box.shell("ls")
        e2b.fail = [httpx.ConnectError("x"), httpx.Response(503)]
        assert "3 passed" in await box.shell("ls")            # 一时的问题自己再试
    asyncio.run(go())


def test_e2b_saying_no_is_said_plainly(tmp_path, e2b):
    async def go():
        box = CloudBox("cloud-abc123", tmp_path, key="wrong", transport=httpx.MockTransport(e2b))
        with pytest.raises(ToolError, match="密钥不对.*额度用完"):
            await box.put(b"")
    asyncio.run(go())
    gw, ws, work, ch, llm, *_ = in_cloud(tmp_path, e2b, FIX)
    e2b.fail = [httpx.Response(200, json=[]), httpx.Response(402, json={"message": "no credits"})]
    asyncio.run(hear(gw, "修一下 add，放到云端跑"))
    assert work.jobs.get(1)["state"] == "stopped" and "E2B 没有接受（402）" in str(ch.cards) and "no credits" not in str(gw.main.session.messages())
