"""沙箱唯一的出口（D98）：在沙箱外面跑，里面的程序上网都得经过它。只用标准库，不 import myagent。

它自己解开 https 再发出去（给里面看的是一张只有沙箱才认的证书），所以每个请求它都看得懂：
- 只连放行了的域名；对方的证书按这个域名核对，请求里写的网站（Host）也必须是它。只看外层的域名不够，
  很多网站共用一个地址：连着 pypi.org 能要到别家的页面，连着 github.com 能要到能传东西的 gist.github.com（第 1 步就漏在这里）；
- 默认放行的软件包站和 GitHub 只能下载，账号、cookie 一律去掉：坏代码带着自己的账号也推不上去；
- 用户放行的网站什么都能发；
- 用户打开的密钥到这里才换上真的，里面只见过一个假的。换了几次记在沙箱外面，到数就不换了。
"""
import asyncio
import base64
import ipaddress
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

SITES = {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "registry.yarnpkg.com", "index.crates.io", "static.crates.io", "crates.io",
         "proxy.golang.org", "sum.golang.org", "conda.anaconda.org", "repo.anaconda.com", "repo.maven.apache.org",
         "github.com", "codeload.github.com", "raw.githubusercontent.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
# Go 的这两个站会替人去访问模块名里写的那个网站，不管的话等于什么网站都能连。只让查这些地方的模块
GO_HOSTS = {"github.com", "gitlab.com", "bitbucket.org", "golang.org", "google.golang.org", "cloud.google.com", "gopkg.in", "go.uber.org", "k8s.io", "sigs.k8s.io",
            "go.opentelemetry.io", "go.mongodb.org", "go.etcd.io", "gorm.io", "gonum.org", "honnef.co", "modernc.org", "rsc.io", "gotest.tools", "mvdan.cc", "filippo.io"}
NAME = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
FAKE_IPS = ipaddress.ip_network("198.18.0.0/15")     # 代理软件给域名分的虚拟地址段，真正连哪里由它按域名决定
SYSTEM_CERTS = Path("/etc/ssl/certs/ca-certificates.crt")
_TOKEN, _CONTROL = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"), re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_HOP = {"connection", "proxy-connection", "proxy-authorization", "keep-alive", "upgrade", "http2-settings", "te", "trailer", "expect"}
DAY = 86400


# ---------------- 证书 ----------------
class Certs:
    """只有沙箱里才认的证书。签发用的私钥在沙箱外面，也不会加进用户自己的系统。"""

    def __init__(self, home: Path):
        self.home, self.lock, self.made = home, threading.Lock(), {}

    @staticmethod
    def _openssl(*args):
        r = subprocess.run(["openssl", *map(str, args)], stdin=subprocess.DEVNULL, capture_output=True)
        if r.returncode:
            raise OSError(f"openssl: {r.stderr.decode('utf-8', 'replace').strip()[-300:]}")

    def _make(self, name: str, *args):
        """写成临时文件再改名：几条命令同时在做也不会读到半个。"""
        part = self.home / f"{name}.{os.getpid()}.{threading.get_ident()}"
        self._openssl(*args, "-out", part)
        part.replace(self.home / name)

    def ready(self) -> Path:
        """返回里面用的那份根证书：系统原来的加上自己的一张。"""
        import fcntl
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.home / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            new_key = ("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256")
            for name in ("ca.key", "leaf.key"):
                if not (self.home / name).is_file():
                    self._make(name, *new_key)
            ca, bundle = self.home / "ca.pem", self.home / "bundle.pem"
            if not ca.is_file():
                self._make("ca.pem", "req", "-x509", "-new", "-key", self.home / "ca.key", "-days", 3650, "-subj", "/CN=Orbit sandbox only",
                           "-addext", "keyUsage=critical,keyCertSign,cRLSign")
                try:                            # Java 不认系统的根证书，要它自己的格式；老版本的 openssl 做不了，那就只有 Java 用不了
                    self._make("trust.p12", "pkcs12", "-export", "-nokeys", "-in", ca, "-jdktrust", "anyExtendedKeyUsage", "-passout", "pass:changeit")
                except OSError:
                    pass
            if not bundle.is_file() or bundle.stat().st_mtime < max(ca.stat().st_mtime, SYSTEM_CERTS.stat().st_mtime):
                part = bundle.with_suffix(".part")
                part.write_bytes(SYSTEM_CERTS.read_bytes().rstrip() + b"\n" + ca.read_bytes())
                part.chmod(0o644)
                part.replace(bundle)
        return bundle

    def context(self, host: str) -> ssl.SSLContext:
        with self.lock:
            if host not in self.made:
                pem = self.home / f"{host}.pem"
                if not pem.is_file() or pem.stat().st_mtime < max(time.time() - 300 * DAY, (self.home / "ca.pem").stat().st_mtime):
                    self._make(pem.name, "req", "-x509", "-new", "-key", self.home / "leaf.key", "-CA", self.home / "ca.pem", "-CAkey", self.home / "ca.key",
                               "-days", 390, "-subj", "/CN=sandbox", "-addext", f"subjectAltName=DNS:{host}", "-addext", "extendedKeyUsage=serverAuth",
                               "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "keyUsage=critical,digitalSignature")
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(pem, self.home / "leaf.key")
                ctx.set_alpn_protocols(["http/1.1"])
                self.made[host] = ctx
            return self.made[host]


# ---------------- 一个请求 ----------------
class Refused(Exception):
    """(状态码, 给里面看的说明)"""


@dataclass
class Key:
    """用户打开的一个密钥。里面的程序拿到的是 fake，和真的一样长；只有发给 host 的请求才换成真的。"""
    name: str
    host: str
    real: str
    fake: str
    max: int

    def put(self, value: str) -> "str | None":
        """请求头里整个就是它（或者“Bearer 它”、用户名密码里的一半）才换。夹在别的字里的不换：那不是在用密钥，是想把它带出去。"""
        if value == self.fake:
            return self.real
        scheme, _, rest = value.partition(" ")
        if rest == self.fake:
            return f"{scheme} {self.real}"
        if scheme.lower() == "basic":
            try:
                pair = base64.b64decode(rest, validate=True).decode("latin-1").split(":", 1)
            except ValueError:
                return None
            if self.fake in pair:
                return "Basic " + base64.b64encode(":".join(self.real if p == self.fake else p for p in pair).encode("latin-1")).decode()
        return None

    def fill(self, target: str, headers: list) -> "tuple[str, list, bool]":
        path, mark, query = target.partition("?")
        pairs, hit = query.split("&"), False
        for i, pair in enumerate(pairs):
            name, eq, value = pair.partition("=")
            if eq and unquote(value) == self.fake:
                pairs[i], hit = f"{name}={quote(self.real, safe='')}", True
        out = []
        for name, value in headers:
            new = self.put(value)
            hit |= new is not None
            out.append((name, value if new is None else new))
        return path + mark + "&".join(pairs), out, hit


def only_download(host: str, method: str, target: str, sites) -> "str | None":
    """默认放行的站能不能发这个请求；不能就说为什么。"""
    path = target.partition("?")[0]
    if method == "POST" and host == "github.com" and re.fullmatch(r"/[^/]+/[^/]+/git-upload-pack", path):
        return None                                     # git clone、fetch 就是这样取东西的
    if method == "POST" and host in ("registry.npmjs.org", "registry.yarnpkg.com") and path.startswith("/-/npm/v1/security/"):
        return None                                     # npm 装完问一声有没有已知漏洞
    if method not in ("GET", "HEAD") or "git-receive-pack" in unquote(target):
        return f"{host} is download-only in this sandbox"
    if host in ("proxy.golang.org", "sum.golang.org"):
        path = path.removeprefix("/sumdb/sum.golang.org")
        module = path.removeprefix("/lookup").lstrip("/").split("/")[0].split("@")[0]
        if not path.startswith(("/latest", "/tile/", "/supported")) and ("%" in path or module not in GO_HOSTS | set(sites)):
            return f"Go modules from {module[:80]} are not on the allowed list"
    return None


def fields(lines: "list[str]") -> list:
    out = []
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or not _TOKEN.fullmatch(name):
            raise Refused(400, "malformed header")
        out.append((name, value.strip(" \t")))
    return out


def length(headers: list) -> "int | None":
    """正文多长；分块发的是 None，没写的是 -1。写法含糊的一律不收：两边理解不一样，就能在一个请求里藏第二个。"""
    size, coding = ([v for n, v in headers if n.lower() == key] for key in ("content-length", "transfer-encoding"))
    if len(size) + len(coding) > 1 or [c.lower() for c in coding] not in ([], ["chunked"]) or size and not re.fullmatch(r"\d{1,15}", size[0]):
        raise Refused(400, "ambiguous body length")
    return None if coding else int(size[0]) if size else -1


@dataclass
class Request:
    method: str
    target: str
    headers: list
    size: "int | None"
    old: bool               # HTTP/1.0：不认分块，也不留连接
    last: bool              # 说了办完就断
    wait: bool              # 先问一声再发正文（Expect: 100-continue）


def parse(raw: bytes, host: str) -> Request:
    first, *rest = raw.removesuffix(b"\r\n\r\n").decode("latin-1").split("\r\n")
    words = first.split(" ")
    if len(words) != 3 or not re.fullmatch(r"[A-Z]{1,20}", words[0]) or not words[1].startswith("/") or not re.fullmatch(r"HTTP/1\.[01]", words[2]) or any(map(_CONTROL.search, (first, *rest))):
        raise Refused(400, "malformed request")
    headers = fields(rest)
    if [v.lower().removesuffix(":443").rstrip(".") for n, v in headers if n.lower() == "host"] != [host]:
        raise Refused(403, f"the Host header must be {host}")
    size, old = length(headers), words[2] == "HTTP/1.0"
    said = {n.lower(): v.lower() for n, v in headers}
    return Request(words[0], words[1], [h for h in headers if h[0].lower() not in _HOP], 0 if size == -1 else size, old,
                   old or "close" in said.get("connection", ""), "expect" in said)


async def payload(reader, size: "int | None"):
    """正文一段段地给，正好到它说的长度为止；-1 是一直到对方断开。"""
    if size is None:
        while True:
            line = (await reader.readuntil(b"\r\n"))[:-2].split(b";")[0].strip()
            if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", line):
                raise ValueError(line)
            if (left := int(line, 16)) == 0:
                while await reader.readuntil(b"\r\n") != b"\r\n":       # 结尾附带的头不要
                    pass
                return
            async for data in payload(reader, left):
                yield data
            if await reader.readexactly(2) != b"\r\n":
                raise ValueError("chunk")
    while size:
        data = await reader.read(min(size, 65536) if size > 0 else 65536)
        if not data:
            if size < 0:
                return
            raise asyncio.IncompleteReadError(b"", size)
        size -= len(data) if size > 0 else 0
        yield data


def chunk(data: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(data), data)


class Mask:
    """对方把密钥原样写在回复里的（报错、回显），换回假的。防的是不小心，不防对方存心泄露：密钥本来就是发给它的。"""

    def __init__(self, keys: "list[Key]"):
        self.pairs, self.held = [(k.real.encode("latin-1"), k.fake.encode("latin-1")) for k in keys], b""

    def __call__(self, data: bytes, last: bool = False) -> bytes:
        data = self.held + data
        for real, fake in self.pairs:
            data = data.replace(real, fake)
        # 结尾正好是密钥的开头，等下一段来了再看；别的都马上放行，不拖慢一个字一个字往外蹦的回复
        keep = 0 if last else max((n for real, _ in self.pairs for n in range(1, min(len(real), len(data) + 1)) if data.endswith(real[:n])), default=0)
        self.held = data[len(data) - keep:]
        return data[:len(data) - keep]


# ---------------- 代理 ----------------
class Proxy:
    def __init__(self, sites: set, certs: Certs, keys: "list[Key]" = (), counts: "Path | None" = None):
        """sites：用户另外放行的；counts：密钥用了几次记在哪个目录。"""
        self.sites, self.certs, self.keys, self.counts = set(sites), certs, list(keys), counts
        self.denied, self.spent, self.idle = [], [], {}
        self.upstream = ssl.create_default_context()

    def refuse(self, host: str):
        if host not in self.denied and len(self.denied) < 20:
            self.denied.append(host)

    async def __call__(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            method, target = head.split(b"\r\n")[0].decode("latin-1").split()[:2]
            host, _, port = target.rpartition(":")
            host = host.lower().rstrip(".")
            if method != "CONNECT" or port != "443":
                return await self.say(writer, 403, "only https (port 443) is allowed")
            if host not in SITES | self.sites | {k.host for k in self.keys}:
                self.refuse(host if NAME.fullmatch(host) else "（不是域名的地址）")
                return await self.say(writer, 403, f"{host[:80]} is not on the allowed list")
            context = await asyncio.to_thread(self.certs.context, host)
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await writer.drain()
            await writer.start_tls(context)
            try:
                while await self.exchange(host, reader, writer):
                    pass
            except Refused as e:
                await self.say(writer, *e.args)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    async def exchange(self, host: str, reader, writer) -> bool:
        """办一个请求；返回这条连接还能不能接着用。连接留着是为了快（每次重新连要一两秒），每个请求还是从头查一遍。"""
        req = parse(await reader.readuntil(b"\r\n\r\n"), host)
        if host in SITES:
            if why := only_download(host, req.method, req.target, self.sites):
                if why.startswith("Go modules") and NAME.fullmatch(name := why.split()[3]):
                    self.refuse(name)
                raise Refused(403, why)
            req.headers = [h for h in req.headers if h[0].lower() not in ("authorization", "cookie")]
        used = []
        for k in self.keys:
            if k.host != host:
                continue
            req.target, req.headers, hit = k.fill(req.target, req.headers)
            if hit and not self.take(k):
                self.spent.append(k.name)
                raise Refused(403, f"{k.name} has been used {k.max} times in this task, which is the limit")
            used += [k] if hit else []
        if used:                                        # 压缩过的看不出里面有没有密钥
            req.headers = [h for h in req.headers if h[0].lower() != "accept-encoding"] + [("Accept-Encoding", "identity")]
        if req.wait:
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        head = "".join([f"{req.method} {req.target} HTTP/1.1\r\n", *(f"{n}: {v}\r\n" for n, v in req.headers), "\r\n"]).encode("latin-1")
        while True:
            up_r, up_w, again = await self.reach(host)
            sending = asyncio.create_task(self.send(reader, req.size, up_w, head))
            keep = False
            try:
                try:
                    code, version, headers = await self.reply_head(up_r)
                except (OSError, asyncio.IncompleteReadError):
                    if again and req.size == 0 and req.method in ("GET", "HEAD"):       # 留着的连接已经被对方关了：换一条新的再来
                        continue
                    raise Refused(502, f"{host} closed the connection") from None
                size = 0 if req.method == "HEAD" or code in (204, 304) else length(headers)
                keep = await self.answer(up_r, writer, req, code, headers, size, used) and version == b"HTTP/1.1" and sending.done() and not sending.exception()
                return keep and not req.last
            finally:
                sending.cancel()
                if keep:
                    self.idle.setdefault(host, []).append((up_r, up_w))
                else:
                    up_w.close()

    async def reach(self, host: str):
        """连上这个网站：有留着的先用。返回 (读, 写, 是不是留着的)。"""
        while self.idle.get(host):
            r, w = self.idle[host].pop()
            if not r.at_eof() and not w.is_closing():
                return r, w, True
        if (address := await self.resolve(host)) is None:
            raise Refused(502, f"{host} has no public address")
        try:
            return *await asyncio.wait_for(asyncio.open_connection(address, 443, ssl=self.upstream, server_hostname=host, limit=2**17), 30), False
        except (OSError, asyncio.TimeoutError) as e:
            raise Refused(502, f"cannot reach {host}: {type(e).__name__}") from None

    @staticmethod
    async def send(reader, size, up_w, head: bytes):
        try:
            up_w.write(head)
            async for data in payload(reader, size):
                up_w.write(chunk(data) if size is None else data)
                await up_w.drain()
            up_w.write(b"0\r\n\r\n" if size is None else b"")
            await up_w.drain()
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            up_w.close()                                # 正文没发完：断开，别让对方当成完整的一个
            raise

    @staticmethod
    async def reply_head(up_r) -> "tuple[int, bytes, list]":
        while True:
            first, *rest = (await up_r.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
            version, code = first.split(b" ")[:2]
            if not code.startswith(b"1"):               # “可以发了”这类中间的回话，前面已经替它回过
                return int(code), version, fields([ln.decode("latin-1") for ln in rest])

    @staticmethod
    async def answer(up_r, writer, req: Request, code: int, headers: list, size: "int | None", used: "list[Key]") -> bool:
        """把回复转给里面；返回对方那条连接还能不能留着。"""
        said = {n.lower(): v.lower() for n, v in headers}
        if used and said.get("content-encoding", "identity") != "identity":
            raise Refused(502, "the site sent a compressed reply although asked not to")
        chunked, last = size is None and not req.old, req.last or size == -1
        drop = _HOP | {"alt-svc"} | (set() if chunked else {"transfer-encoding"})
        mask = Mask(used)
        head = "".join([f"HTTP/1.1 {code} \r\n", *(f"{n}: {v}\r\n" for n, v in headers if n.lower() not in drop), f"Connection: {'close' if last or req.old else 'keep-alive'}\r\n\r\n"])
        writer.write(mask(head.encode("latin-1"), last=True))

        async def give(data: bytes):
            if data:
                writer.write(chunk(data) if chunked else data)
                await writer.drain()
        async for data in payload(up_r, size):
            await give(mask(data))
        await give(mask(b"", last=True))
        writer.write(b"0\r\n\r\n" if chunked else b"")
        await writer.drain()
        if last:
            req.last = True
        return size != -1 and "close" not in said.get("connection", "")

    def take(self, key: Key) -> bool:
        """记一次。记在沙箱外面，几条命令同时在跑也不会多用。"""
        import fcntl
        with open(self.counts / f"used-{key.name}", "ab") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            if os.fstat(f.fileno()).st_size >= key.max:
                return False
            f.write(b".")
        return True

    def used(self) -> dict:
        return {k.name: p.stat().st_size for k in self.keys if (p := self.counts / f"used-{k.name}").is_file()}

    @staticmethod
    async def resolve(host: str) -> "str | None":
        try:
            found = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            return None
        ips = sorted({info[4][0] for info in found}, key=lambda a: ":" in a)
        return next((a for a in ips if ipaddress.ip_address(a).is_global or ipaddress.ip_address(a) in FAKE_IPS), None)      # 连的就是查过的这个地址，不再解析第二遍

    @staticmethod
    async def say(writer, code: int, text: str):
        text = f"sandbox: {text}\n"
        writer.write(f"HTTP/1.1 {code} Blocked\r\nContent-Type: text/plain\r\nContent-Length: {len(text)}\r\nConnection: close\r\n\r\n{text}".encode("latin-1", "replace"))
        await writer.drain()


def serve(proxy: Proxy, path: str):
    """在另一个线程里开着，跟着这条命令一起结束。"""
    ready = threading.Event()

    async def main():
        server = await asyncio.start_unix_server(proxy, path, limit=2**17)
        os.chmod(path, 0o666)               # 在只有这个沙箱看得到的目录里
        ready.set()
        async with server:
            await server.serve_forever()
    threading.Thread(target=lambda: asyncio.run(main()), daemon=True).start()
    ready.wait(10)
