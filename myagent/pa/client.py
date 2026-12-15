"""pa 的连接层：读 PA_HOME/gateway.json 拿端口和 token，握手，收发 JSON Lines（协议见 channels/local.py）。"""
import asyncio
import json
from pathlib import Path

from ..personal.channels.local import MAX_LINE, PROTO, state_path


class GatewayOffline(Exception):
    """网关没在运行，或者状态文件是上一次留下的。"""


class GatewayRejected(Exception):
    """网关拒绝了握手（token 不对、coding sub-agent 运行中等），文本直接给用户看。"""


def load_state(home: Path) -> dict | None:
    path = state_path(home)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Client:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, welcome: dict, state: dict):
        self.reader, self.writer, self.welcome, self.state = reader, writer, welcome, state

    async def send(self, obj: dict):
        self.writer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.writer.drain()

    async def recv(self) -> dict | None:
        """下一条消息；连接断开返回 None。"""
        try:
            line = await self.reader.readline()
        except (ConnectionError, asyncio.LimitOverrunError, ValueError):
            return None
        if not line:
            return None
        try:
            return json.loads(line)
        except ValueError:
            return {"type": "error", "text": "收到无法解析的消息"}

    async def close(self):
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


async def connect(home: Path, *, client: str = "cmd", timeout: float = 5.0) -> Client:
    state = load_state(home)
    if not state:
        raise GatewayOffline("网关没在运行。先执行 orbit start（调试用 orbit gateway --foreground）。")
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", int(state["port"]), limit=MAX_LINE), timeout)
    except (OSError, asyncio.TimeoutError):
        raise GatewayOffline("连不上网关（状态文件可能是上次异常退出留下的）。执行 orbit start 重新启动。")
    writer.write((json.dumps({"type": "hello", "token": state["token"], "client": client, "proto": PROTO}) + "\n")
                 .encode("utf-8"))
    await writer.drain()
    try:
        line = await asyncio.wait_for(reader.readline(), timeout)
        first = json.loads(line or b"{}")
    except (asyncio.TimeoutError, ValueError, ConnectionError):
        writer.close()
        raise GatewayOffline("网关没有响应握手。")
    if first.get("type") != "welcome":
        writer.close()
        raise GatewayRejected(first.get("text") or "网关拒绝了连接")
    return Client(reader, writer, first, state)


async def run_once(home: Path, text: str, *, on_event=None, approve=None) -> tuple[str, list[dict]]:
    """发一条输入（斜杠命令或对话），等到这一轮的 reply。返回 (回复文本, 途中收到的事件)。

    approve(event) -> "once" | "task" | "deny"；不给就一律拒绝（非交互场景不能替用户点允许）。"""
    c = await connect(home, client="cmd")
    events: list[dict] = []
    try:
        await c.send({"type": "input", "text": text})
        while True:
            msg = await c.recv()
            if msg is None:
                raise GatewayOffline("网关断开了连接。")
            if on_event:
                on_event(msg)
            t = msg.get("type")
            if t == "reply":
                return msg.get("text") or "", events
            if t == "error":
                raise GatewayRejected(msg.get("text") or "网关返回错误")
            if t == "approval_request":
                choice = approve(msg) if approve else "deny"
                await c.send({"type": "approval", "id": msg["id"], "choice": choice})
            events.append(msg)
    finally:
        await c.close()


async def request(home: Path, obj: dict, *, until: str) -> dict:
    """发一条控制消息（status / shutdown / ping），等某种类型的回应。"""
    c = await connect(home, client="cmd")
    try:
        await c.send(obj)
        while True:
            msg = await c.recv()
            if msg is None:
                return {"type": "closed"}
            if msg.get("type") == until:
                return msg
    finally:
        await c.close()
