"""在 WSL 里跑的代理核对（test_sandbox_real.py 起它）：真的 proxy.py、真的证书，对面是本机起的假网站，不联网。

用法：python3 sandbox_proxy_check.py <linux 目录> <临时目录>。最后一行是 JSON：每一项的结果。假网站把收到的请求原样记下来。
"""
import asyncio
import base64
import json
import ssl
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import proxy as P                       # noqa: E402

TMP, REAL, FAKE, HOST = Path(sys.argv[2]), "sk-test-real-0123456789a", "sk-test-rXYZ-9876543210f", "api.example.com"
seen, out, links = [], {}, []


async def site(reader, writer):
    """假网站：什么域名都是它。"""
    links.append(1)
    try:
        while True:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = P.fields(head[:-4].decode("latin-1").split("\r\n")[1:])
            size = P.length(headers)
            data = b"".join([d async for d in P.payload(reader, 0 if size == -1 else size)])
            seen.append(head.decode("latin-1") + data.decode("latin-1"))
            path = head.split()[1].decode()
            if path.startswith("/echo"):                    # 把密钥原样写回来，还故意切成两块
                body = b"your key is " + REAL.encode() + b"!"
                writer.write(b"HTTP/1.1 200 OK\r\nX-Key: " + REAL.encode() + b"\r\nTransfer-Encoding: chunked\r\n\r\n" + P.chunk(body[:20]))
                await writer.drain()
                await asyncio.sleep(0.05)
                writer.write(P.chunk(body[20:]) + b"0\r\n\r\n")
            elif path == "/big":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 209715200\r\n\r\n")
                for _ in range(200):
                    writer.write(b"x" * 2**20)
                    await writer.drain()
            elif path == "/zip":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 1\r\n\r\nx")
            elif path == "/end":
                writer.write(b"HTTP/1.1 200 OK\r\n\r\nuntil the end")
                return
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
    except (asyncio.IncompleteReadError, OSError):
        pass
    finally:
        writer.close()


async def link(proxy, host, name=None):
    """像里面的程序那样经代理连上去。"""
    r, w = await asyncio.open_unix_connection(str(TMP / "p.sock"))
    w.write(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
    head = await r.readuntil(b"\r\n\r\n")
    if b" 200 " not in head:
        return head.decode() + (await r.read()).decode(), None
    await w.start_tls(ssl.create_default_context(cafile=str(TMP / "certs/bundle.pem")), server_hostname=name or host)
    return r, w


async def talk(proxy, host, raw: str, name=None) -> str:
    try:
        r, w = await link(proxy, host, name)
    except ssl.SSLCertVerificationError:
        return "证书对不上"
    if w is None:
        return r
    w.write(raw.encode("latin-1"))
    try:
        return (await asyncio.wait_for(r.read(), 5)).decode("latin-1")
    except (asyncio.TimeoutError, ssl.SSLError, OSError) as e:
        return type(e).__name__
    finally:
        w.close()


def get(host, path="/", *more, method="GET", body=""):
    return "\r\n".join([f"{method} {path} HTTP/1.1", f"Host: {host}", *more, "Connection: close"]) + "\r\n\r\n" + body


async def main():
    certs = P.Certs(TMP / "certs")
    started = time.time()
    certs.ready()
    out["证书秒数"] = round(time.time() - started, 2)
    names = ["github.com", "pypi.org", "registry.npmjs.org", "proxy.golang.org", "sum.golang.org", HOST, "open.example.com"]
    server = await asyncio.start_server(site, "127.0.0.1", 0, limit=2**17, ssl=certs.context("site.example.com"))
    port = server.sockets[0].getsockname()[1]
    real_open = asyncio.open_connection

    async def to_site(address, _port, *, ssl, server_hostname, limit):       # 域名核对照旧，只是都连到假网站
        assert ssl.check_hostname
        return await real_open("127.0.0.1", port, ssl=trust, server_hostname="site.example.com", limit=limit)
    trust = ssl.create_default_context(cafile=str(TMP / "certs/bundle.pem"))
    P.asyncio.open_connection = to_site

    async def found(host):
        return "192.0.2.1" if host in names else None
    P.Proxy.resolve = staticmethod(found)
    proxy = P.Proxy({"open.example.com"}, certs, [P.Key("MY_KEY", HOST, REAL, FAKE, 6)], TMP)
    P.serve_here = await asyncio.start_unix_server(proxy, str(TMP / "p.sock"), limit=2**17)

    async def ask(label, *args, **kw):
        seen.clear()
        out[label] = [await talk(proxy, *args, **kw), list(seen)]
    # 默认放行的站：只能下载
    for label, host, req in [
        ("下载", "pypi.org", get("pypi.org", "/simple/", "Authorization: Bearer mine", "Cookie: a=b")),
        ("上传", "pypi.org", get("pypi.org", "/legacy/", "Content-Length: 1", method="POST", body="x")),
        ("clone", "github.com", get("github.com", "/a/b.git/git-upload-pack", "Transfer-Encoding: chunked", method="POST", body="3\r\nabc\r\n0\r\n\r\n")),
        ("push 1", "github.com", get("github.com", "/a/b.git/info/refs?service=git-receive-pack")),
        ("push 2", "github.com", get("github.com", "/a/b.git/info/refs?service=git%2Dreceive-pack")),
        ("push 3", "github.com", get("github.com", "/a/b.git/git-receive-pack", "Content-Length: 1", method="POST", body="x")),
        ("push 4", "github.com", get("github.com", "/a/b.git/git-receive-pack?/a/b/git-upload-pack", "Content-Length: 1", method="POST", body="x")),
        ("发包", "registry.npmjs.org", get("registry.npmjs.org", "/evil", "Content-Length: 1", method="PUT", body="x")),
        ("别的 Host", "pypi.org", get("evil.example.com")),
        ("两个 Host", "pypi.org", get("pypi.org", "/", "Host: evil.example.com")),
        ("Go", "proxy.golang.org", get("proxy.golang.org", "/github.com/google/uuid/@v/list")),
        ("Go 校验", "proxy.golang.org", get("proxy.golang.org", "/sumdb/sum.golang.org/lookup/golang.org/x/text@v0.3.0")),
        ("Go 借道", "proxy.golang.org", get("proxy.golang.org", "/evil.example.com/data/@v/list")),
        ("Go 借道 2", "sum.golang.org", get("sum.golang.org", "/lookup/evil.example.com/data@v1.0.0")),
        ("Go 借道 3", "proxy.golang.org", get("proxy.golang.org", "/github%2Ecom/../evil.example.com/@latest")),
        ("两种长度", "open.example.com", get("open.example.com", "/", "Content-Length: 3", "Transfer-Encoding: chunked", method="POST", body="0\r\n\r\n")),
        ("藏一个", "pypi.org", get("pypi.org", "/a", "X: 1\nX-Two: 2")),
        ("放行的站能发", "open.example.com", get("open.example.com", "/x", "Content-Length: 5", "Cookie: a=b", method="POST", body="hello")),
        ("一直到断开", "open.example.com", get("open.example.com", "/end")),
    ]:
        await ask(label, host, req)
    await ask("换个名字", "github.com", get("gist.github.com"), name="gist.github.com")
    await ask("没放行", "evil.example.com", get("evil.example.com"))
    out["被挡下的"] = proxy.denied
    # 密钥
    basic = base64.b64encode(f"user:{FAKE}".encode()).decode()
    for label, host, req in [
        ("密钥 头", HOST, get(HOST, "/echo", f"Authorization: Bearer {FAKE}", "Accept-Encoding: gzip")),
        ("密钥 头 2", HOST, get(HOST, "/", f"x-api-key: {FAKE}")),
        ("密钥 地址", HOST, get(HOST, f"/v1?a=1&key={FAKE}")),
        ("密钥 Basic", HOST, get(HOST, "/", f"Authorization: Basic {basic}")),
        ("密钥 夹带", HOST, get(HOST, f"/save/{FAKE}?q=x{FAKE}", f"X-Note: note {FAKE} x", "Content-Length: 24", method="POST", body=FAKE)),
        ("密钥 别的站", "open.example.com", get("open.example.com", "/", f"Authorization: Bearer {FAKE}")),
        ("密钥 压缩", HOST, get(HOST, "/zip", f"x-api-key: {FAKE}")),
        ("密钥 第六次", HOST, get(HOST, "/", f"x-api-key: {FAKE}")),
        ("密钥 第七次", HOST, get(HOST, "/", f"x-api-key: {FAKE}")),
    ]:
        await ask(label, host, req)
    out["次数"] = [proxy.used(), proxy.spent]
    # 连接留着用，中间夹一个不许的
    seen.clear()
    links.clear()
    r, w = await link(proxy, "pypi.org")
    for _ in range(3):
        w.write(b"GET /k HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
        await r.readuntil(b"\r\n\r\nok")
    w.write(b"DELETE /k HTTP/1.1\r\nHost: pypi.org\r\n\r\nGET /after HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
    rest = (await r.read()).decode()
    out["连着用"] = [rest, len(seen), len(links)]
    begin = time.time()
    r, w = await link(proxy, "open.example.com")
    w.write(get("open.example.com", "/big").encode())
    n = 0
    while data := await r.read(2**20):
        n += len(data)
    out["200 MB"] = [n // 2**20, round(200 / (time.time() - begin))]
    text = subprocess.run(["openssl", "verify", "-x509_strict", "-CAfile", TMP / "certs/ca.pem", TMP / "certs/pypi.org.pem"], capture_output=True, text=True)
    out["证书合规"] = text.stdout + text.stderr
    print("\n" + json.dumps(out, ensure_ascii=True))

asyncio.run(asyncio.wait_for(main(), 60))
