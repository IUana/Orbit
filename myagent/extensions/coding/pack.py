"""复制进沙箱的东西：挑哪些文件，把密钥留在外面（D98）。

- git 项目带跟踪的和没忽略的文件；不是 git 的带全部，跳过依赖目录。.git 不带：里面的地址常常嵌着令牌。
- 名字像密钥的（.env、私钥、凭证）整个不带；内容里夹着密钥的，换成同样长短、同样字符种类的假的，代码照样能跑。
  换过的那几行合回来时对得上原样，不会把假的写进原项目（见 merge.py 的逐行合并）。
- 没带进去的都列给用户看：少了文件，里面的结果可能不一样。
"""
import hashlib
import io
import random
import re
import string
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ...personal.memory.write_filter import swap_secrets
from ...personal.ptools import SKIP_DIRS, walk_files
from ...tools import SECRET_NAME, ToolError

MAX_FILE, MAX_TOTAL, MAX_FILES = 20 * 2**20, 500 * 2**20, 20_000
SCAN = 2 * 2**20                    # 比这大的不找密钥：多半是数据
SKIP = SKIP_DIRS | {".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".idea", "target", ".gradle", "site-packages"}
_SECRET_FILE = re.compile(
    r"(?i)^(\.env(\..+)?|.+\.env|\.netrc|_netrc|\.pypirc|\.npmrc|\.git-credentials|\.htpasswd|id_(rsa|dsa|ecdsa|ed25519).*|.+\.(pem|key|p12|pfx|jks|keystore|kdbx|ppk)"
    r"|credentials(\.\w+)?|secrets?\.(json|ya?ml|toml|ini|txt)|service[-_]?account.*\.json|client_secret.*\.json|token\.json|settings\.local\.json)$")
_ENV_FILE = re.compile(r"(?i)^(\.env(\..+)?|.+\.env)$")
_KEY_NAME, _KEY_VALUE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}"), re.compile(r"[!-~]{8,4096}")
_SAMPLE = re.compile(r"(?i)\.(example|sample|template|dist)$|^\.env\.(example|sample|template|dist)$")
_CONFIG = {".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf", ".properties", ".xml"}


def is_secret_file(name: str) -> bool:
    return bool(_SECRET_FILE.match(name)) and not _SAMPLE.search(name)


@dataclass
class Picked:
    files: list[str] = field(default_factory=list)          # 相对路径，用 / 分隔
    left: dict[str, str] = field(default_factory=dict)      # {没带的文件: 原因}
    size: int = 0
    git: bool = False


def _git_files(ws: Path) -> list[str] | None:
    """项目在 git 里就问 git；没装 git、不是 git 项目返回 None。"""
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(ws), "ls-files", "-co", "--exclude-standard", "-z"], capture_output=True, timeout=60,
                           stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [f for f in r.stdout.decode("utf-8", "replace").split("\0") if f] if r.returncode == 0 else None


def pick(ws: Path) -> Picked:
    """挑出要带的文件。太大就直说，让用户指到具体的项目。"""
    listed, out, root = _git_files(ws), Picked(), ws.resolve()
    out.git = listed is not None
    names = listed if out.git else (p.relative_to(ws).as_posix() for p in walk_files(ws))
    seen = 0
    for name in names:
        path, parts = ws / name, PurePosixPath(name).parts
        if not out.git and any(p.lower() in SKIP for p in parts[:-1]) or not path.is_file():      # git 记着、但已经删掉的也在这里跳过
            continue
        seen += 1
        if seen > MAX_FILES:
            raise ToolError(f"{ws} 里超过 {MAX_FILES} 个文件，不能整个带进沙箱。把工作区指到具体的那个项目。")
        size = path.stat().st_size
        if is_secret_file(parts[-1]):
            out.left[name] = "密钥"
        elif not path.resolve().is_relative_to(root):
            out.left[name] = "指向项目外面的链接"
        elif size > MAX_FILE:
            out.left[name] = f"{size / 2**20:.0f} MB，太大"
        else:
            out.files.append(name)
            out.size += size
    if out.git:             # git 忽略的 .env 不在上面的名单里，也要说一声：里面的人不知道少了它，会以为项目坏了
        out.left |= {p.name: "密钥" for p in ws.iterdir() if is_secret_file(p.name) and p.is_file()}
    if out.size > MAX_TOTAL:
        raise ToolError(f"{ws} 要带的文件一共 {out.size / 2**20:.0f} MB，超过 {MAX_TOTAL // 2**20} MB，不能整个带进沙箱。把工作区指到具体的那个项目，或者把数据文件写进 .gitignore。")
    return out


def env_keys(ws: Path, left) -> dict[str, tuple[str, str]]:
    """项目的 .env 里有哪些像密钥的：{名字: (值, 在哪个文件)}。left：没带进去的文件。现用现读，值不存、不进日志。"""
    from dotenv import dotenv_values
    out = {}
    for name in sorted(n for n in left if _ENV_FILE.match(PurePosixPath(n).name)):       # .env.local 排在 .env 后面，盖掉它，和常见的框架一样
        try:
            found = dotenv_values(ws / name, interpolate=False)
        except (OSError, UnicodeError):
            continue
        out |= {k: (v, name) for k, v in found.items() if v and _KEY_NAME.fullmatch(k) and SECRET_NAME.search(k) and _KEY_VALUE.fullmatch(v) and fake(v) != v}
    return out


def fake(secret: str) -> str:
    """同一个密钥每次换出来都一样，长短和字符种类不变，开头几个字符留着：认格式的代码和测试照样过。"""
    rng = random.Random(hashlib.sha256(b"orbit-fake" + secret.encode("latin-1", "replace")).digest())
    keep = min(4, len(secret) // 4)
    kinds = (string.ascii_lowercase, string.ascii_uppercase, string.digits)
    return secret[:keep] + "".join(next((rng.choice(k) for k in kinds if ch in k), ch) for ch in secret[keep:])


def clean(name: str, data: bytes, known=()) -> tuple[bytes, int]:
    """把内容里的密钥换掉。known：Orbit 自己的密钥，不管长什么样都认得。按 latin-1 读写，什么编码的文件都不会读坏。"""
    if len(data) > SCAN or b"\0" in data[:4096]:
        return data, 0
    text, n = data.decode("latin-1"), 0
    for k in known:
        k = k.encode("utf-8").decode("latin-1")
        n, text = n + text.count(k), text.replace(k, fake(k))
    text, more = swap_secrets(text, fake, assigned=PurePosixPath(name).suffix.lower() in _CONFIG)
    return (text.encode("latin-1"), n + more) if n + more else (data, 0)


def pack(ws: Path, picked: Picked, known=()) -> tuple[bytes, dict[str, int]]:
    """打成一个 zip：送进沙箱的是它，合回来时拿来对照的也是它。返回 (zip, {换过密钥的文件: 几处})。"""
    buf, swapped = io.BytesIO(), {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for name in picked.files:
            try:
                data, n = clean(name, (ws / name).read_bytes(), known)
            except OSError as e:
                picked.left[name] = f"读不了（{e.strerror}）"
                continue
            if n:
                swapped[name] = n
            z.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED)
    return buf.getvalue(), swapped


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
