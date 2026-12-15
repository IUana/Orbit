"""通用 MCP 客户端（D58）：把开源 MCP 服务接进来，只做只读查询。

为什么不把 MCP 工具原样挂给模型，而是包一层：
- 白名单：`PA_HOME/mcp.toml` 里列出的工具才放行（默认只有 12306 的查询类工具）；名字里带下单 / 支付 / 登录 /
  打车之类字样的工具即使写进白名单也拒绝（不变量 12）；
- 返回值由调用方（`life/travel_sources.py`）裁成固定字段并限长，这里只做总长度兜底；模型看不到原始大 JSON；
- 子进程在空目录里启动、只继承最小环境变量：mcp-server-12306 会读 cwd 下的 `.env`，项目根目录的 `.env`
  里有密钥，不能让它看见；dotenv 加载进 `os.environ` 的 `LLM_*` 等变量也不传下去（`env=None` 时 SDK
  只传 PATH / APPDATA / TEMP 这类白名单变量）；
- 结果缓存 10 分钟：同一次规划里修改行程不重复查；只在用户发起规划时查，不定时轮询（不变量 12）。

`mcp` SDK 只在真的连接时才 import：测试和没装 SDK 的环境注入假的 opener。
"""
import json
import logging
import re
import shutil
import sys
import time
import tomllib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("myagent.mcp")

CACHE_TTL = 600            # 秒
MAX_RESULT_CHARS = 200_000  # 单次返回的兜底上限（12306 一条线路几十个车次约 20KB）
# 只读边界：工具名里出现这些就不放行（不变量 12：不下单、不支付、不登录、不打车、不对外发消息）
FORBIDDEN = re.compile(r"order|pay|book|buy|purchase|login|signin|taxi|ride|send|下单|支付|购买|登录|打车", re.I)

DEFAULT_SERVERS = {
    # drfccv/mcp-server-12306（MIT，Python，uvx 启动，无需 key）：只放行查询类工具
    "train12306": {"command": "uvx", "args": ["mcp-server-12306"],
                   "tools": ["query-tickets", "query-ticket-price", "search-stations", "query-transfer"]},
}


class MCPError(Exception):
    """MCP 服务不可用、工具不在白名单、或者工具自己报错。调用方把它转成“未查询（原因）”。"""


@dataclass
class ServerSpec:
    name: str
    command: str | None = None          # stdio：可执行文件
    args: list[str] = field(default_factory=list)
    url: str | None = None              # Streamable HTTP（高德等远程服务预留）
    tools: tuple[str, ...] = ()
    enabled: bool = True
    timeout: float = 60.0


def _resolve_command(cmd: str) -> str:
    """网关由 pa 用 sys.executable 拉起时 PATH 里不一定有 conda 环境的 Scripts 目录：先找解释器旁边的。"""
    if Path(cmd).is_absolute():
        return cmd
    here = Path(sys.executable).parent
    for d in (here / "Scripts", here):
        for name in (cmd + ".exe", cmd):
            if (d / name).is_file():
                return str(d / name)
    return shutil.which(cmd) or cmd


def load_specs(path: Path | None) -> dict[str, ServerSpec]:
    """默认配置 + `mcp.toml` 覆盖。toml 写法：

        [servers.train12306]
        enabled = false                 # 关掉
        command = "C:/.../uvx.exe"      # 换启动命令
        tools = ["query-tickets"]       # 收窄白名单
    """
    raw = {k: dict(v) for k, v in DEFAULT_SERVERS.items()}
    if path is not None and Path(path).is_file():
        try:
            user = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("servers", {})
        except (OSError, tomllib.TOMLDecodeError) as e:
            log.warning("mcp.toml 读不了，用默认配置：%r", e)
            user = {}
        for name, over in user.items():
            raw.setdefault(name, {}).update(over)
    specs = {}
    for name, d in raw.items():
        tools = tuple(t for t in d.get("tools", ()) if not FORBIDDEN.search(t))
        specs[name] = ServerSpec(name, d.get("command"), list(d.get("args", [])), d.get("url"), tools,
                                 bool(d.get("enabled", True)), float(d.get("timeout", 60)))
    return specs


class MCPClient:
    """一个 MCP 服务的只读客户端。

    `opener()` 是异步上下文管理器，产出 `caller(tool, args) -> str`。默认用 mcp SDK 连真服务；
    测试注入假的。`connected()` 让一次规划里的多次查询共用一个连接（12306 的服务冷启动要好几秒）。
    """

    def __init__(self, spec: ServerSpec, cwd: Path, *, opener=None, ttl: float = CACHE_TTL, now=time.monotonic):
        self.spec, self.cwd, self.ttl, self.now = spec, Path(cwd), ttl, now
        self.opener = opener or self._sdk_opener
        self.cache: dict[str, tuple[float, object]] = {}
        self._caller = None

    @property
    def available(self) -> bool:
        return self.spec.enabled and bool(self.spec.command or self.spec.url)

    @asynccontextmanager
    async def _sdk_opener(self):
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError as e:
            raise MCPError("没有安装 mcp SDK（pip install mcp）") from e
        self.cwd.mkdir(parents=True, exist_ok=True)
        if self.spec.url:
            from mcp.client.streamable_http import streamable_http_client
            transport = streamable_http_client(self.spec.url)
        else:
            # env=None：SDK 只传最小环境变量；cwd 是空目录：不让服务读到项目的 .env
            transport = stdio_client(StdioServerParameters(
                command=_resolve_command(self.spec.command), args=self.spec.args, env=None, cwd=str(self.cwd)))
        async with transport as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()

                async def caller(tool: str, args: dict) -> str:
                    res = await session.call_tool(tool, args)
                    text = "\n".join(getattr(c, "text", "") for c in res.content)
                    if getattr(res, "is_error", False):
                        raise MCPError(text[:200] or "工具报错")
                    return text
                yield caller

    @asynccontextmanager
    async def connected(self):
        if self._caller is not None:      # 已经连着（嵌套使用）
            yield self
            return
        if not self.available:
            raise MCPError(f"{self.spec.name} 没有启用")
        async with self.opener() as caller:
            self._caller = caller
            try:
                yield self
            finally:
                self._caller = None

    async def call(self, tool: str, args: dict):
        """调一次工具：白名单 → 缓存 → 调用 → 解析 JSON（不是 JSON 就返回文本）。"""
        if tool not in self.spec.tools or FORBIDDEN.search(tool):
            raise MCPError(f"{self.spec.name}.{tool} 不在只读白名单里")
        key = tool + json.dumps(args, ensure_ascii=False, sort_keys=True)
        hit = self.cache.get(key)
        if hit and self.now() - hit[0] < self.ttl:
            return hit[1]
        try:
            if self._caller is not None:
                text = await self._caller(tool, args)
            else:
                async with self.connected():
                    text = await self._caller(tool, args)
        except MCPError:
            raise
        except Exception as e:     # 子进程起不来、网络断了：统一成 MCPError，调用方写“未查询”
            raise MCPError(f"{type(e).__name__}: {str(e)[:120]}") from e
        text = (text or "")[:MAX_RESULT_CHARS]
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            value = text
        self.cache[key] = (self.now(), value)
        return value
