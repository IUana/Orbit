"""把沙箱里的改动合回原项目（D98）。全是代码算的，不调模型。

三份内容对照：带进去时的原样（base）、沙箱里改完的（new）、原项目现在的（now）。
- now 没动过：直接用 new；now 也变过：逐行合并；合不到一起就是冲突，有一个冲突就**一个都不写**。
- 沙箱里的文件名不能信：能写到项目外面、.git 里、和 Windows 保留名撞上的一律跳过；没带进去的文件（.env）不许盖。
- 写之前把要盖掉的原文件存一份，合完能撤销；写到一半出错就全部放回去。
"""
import difflib
import io
import re
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .pack import clean, digest, is_secret_file

_BAD = re.compile(r'[<>:"|?*\\\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]|[. ]$')      # 后面几个是能让文件名显示成别的样子的控制符
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$")
_GIT = re.compile(r"(?i)^(\.git|git~\d+)$")               # git~1 是 .git 在 Windows 上的短名字
# 合进来以后，打开项目、装依赖、跑测试、提交、开 agent 时会自己运行或被照着做的文件
_RUNS = re.compile(
    r"(?i)(^|/)(\.vscode/.+|\.idea/.+|\.devcontainer/.+|\.github/(workflows|actions)/.+|\.husky/.+|\.claude/.+|\.cursor/.+|\.myagent/.+|\.gitattributes|\.gitmodules|\.gitlab-ci\.yml"
    r"|\.pre-commit-config\.yaml|\.mcp\.json|\.envrc|\.npmrc|package\.json|setup\.py|pyproject\.toml|conftest\.py|sitecustomize\.py|usercustomize\.py|noxfile\.py|tox\.ini|makefile"
    r"|justfile|cmakelists\.txt|build\.rs|dockerfile|agents\.md|claude\.md|desktop\.ini|autorun\.inf|.+\.(pth|ps1|psm1|bat|cmd|vbs|js[e]|wsf|exe|dll|msi|com|scr|lnk|url|reg|hta|sh))$")


@dataclass
class Change:
    path: str
    old: bytes | None           # None：新文件
    new: bytes | None           # None：删掉

    @property
    def kind(self) -> str:
        return "新增" if self.old is None else "删除" if self.new is None else "修改"

    @property
    def runs(self) -> bool:
        return self.new is not None and bool(_RUNS.search(self.path))

    def lines(self) -> tuple[int, int] | None:
        """(加了几行, 少了几行)；不是文本返回 None。"""
        text = self.diff()
        if text is None:
            return None
        body = text.split("\n")[2:]
        return sum(ln[:1] == "+" for ln in body), sum(ln[:1] == "-" for ln in body)

    def diff(self) -> str | None:
        """逐行的改动；不是文本返回 None。"""
        try:
            a, b = ((x or b"").decode("utf-8").replace("\r\n", "\n").splitlines() for x in (self.old, self.new))
        except UnicodeDecodeError:
            return None
        if any("\0" in ln for ln in (*a, *b)):
            return None
        return "\n".join(ln.rstrip("\n") for ln in difflib.unified_diff(a, b, self.path if self.old is not None else "（没有）", self.path if self.new is not None else "（删掉）", n=3))


def bad_name(path: str) -> str | None:
    """这个路径能不能写进原项目；不能就说为什么。"""
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts or any(_BAD.search(p) or _RESERVED.match(p) for p in parts) or len(path) > 230:
        return "Windows 上写不了这样的文件名"
    if any(_GIT.match(p) for p in parts):
        return ".git 里的东西不带回来"
    if is_secret_file(parts[-1]):
        return "像是放密钥的文件，不带回来"
    return None


def collect(base: bytes, after: bytes, told: dict, left: dict) -> tuple[list[Change], dict[str, str]]:
    """(改动, {没带回来的文件: 原因})。改动只看我们自己存的原样和拿回来的内容，不看沙箱里的说法。"""
    changes, skipped = [], dict(told["skipped"])
    with zipfile.ZipFile(io.BytesIO(base)) as b, zipfile.ZipFile(io.BytesIO(after)) as a:
        before = {i.filename: i for i in b.infolist()}
        by_lower = {n.lower(): n for n in before}
        gone, kept_out = {n for n in told["deleted"] if n in before}, {n.lower() for n in left}
        for info in a.infolist():
            name = info.orig_filename               # 读的时候 \ 会被换成 /，要看它原来的写法
            twin = by_lower.setdefault(name.lower(), name)
            if why := bad_name(name):
                skipped[name] = why
            elif name.lower() in kept_out:
                skipped[name] = "原项目里有这个文件，当时没带进去，不能盖掉它"
            elif twin != name and twin not in gone:
                skipped[name] = f"和 {twin} 只差大小写，在 Windows 上是同一个文件"
            else:
                change = Change(name, b.read(name) if name in before else None, a.read(info))
                if change.old != change.new:
                    changes.append(change)
        changes += [Change(n, b.read(n), None) for n in gone]
    return sorted(changes, key=lambda c: c.path), skipped


def three_way(now: bytes, base: bytes, new: bytes) -> bytes | None:
    """逐行合并；对不上返回 None。用 git 自带的，没装 git 就当对不上，不自己猜。"""
    if b"\0" in now + base + new:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        names = [Path(tmp) / n for n in ("now", "base", "new")]
        for p, data in zip(names, (now, base, new)):
            p.write_bytes(data)
        try:
            r = subprocess.run(["git", "merge-file", "-p", "-q", *map(str, names)], capture_output=True, timeout=60, cwd=tmp, stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout if r.returncode == 0 else None


def _target(ws: Path, path: str) -> Path:
    """真正要写的位置。中间某一层是指向别处的链接就不写。"""
    p = ws / path
    if not p.parent.resolve().is_relative_to(ws.resolve()) or p.is_symlink() or p.is_dir():
        raise OSError(f"{path} 指向项目外面，或者是个文件夹")
    return p


def plan(ws: Path, changes: list[Change], known=()) -> tuple[dict[str, bytes | None], dict[str, str]]:
    """对照原项目现在的样子，算出每个文件该写成什么：({路径: 内容，None 是删掉}, {冲突的文件: 原因})。只看不写。
    带进去时换过密钥的文件和原项目本来就不一样，走逐行合并：没碰过的那几行留原项目的，真的密钥还在。"""
    writes, conflicts = {}, {}
    for c in changes:
        try:
            p = _target(ws, c.path)
            now = p.read_bytes() if p.is_file() else None
        except OSError as e:
            conflicts[c.path] = str(e)
            continue
        if now == c.new:
            continue                        # 已经是这样了：上次合到一半，或者用户自己改成了一样的
        if now == c.old:
            writes[c.path] = c.new
        elif now is None:
            conflicts[c.path] = "原项目里已经把它删了"
        elif c.new is None and c.old == clean(c.path, now, known)[0]:
            writes[c.path] = None
        elif c.new is None:
            conflicts[c.path] = "沙箱里删了它，但原项目里后来改过"
        elif c.old is None:
            conflicts[c.path] = "原项目里后来也有了同名的文件，内容不一样"
        elif (merged := three_way(now, c.old, c.new)) is None:
            conflicts[c.path] = "两边改了同一处"
        elif merged != now:
            writes[c.path] = merged
    return writes, conflicts


def keep_old(ws: Path, writes: dict[str, bytes | None], backup: Path) -> dict[str, str | None]:
    """写之前把要盖掉的原文件存好。返回 {路径: 会写成的指纹}：调用方先记下它再写，写到一半程序没了，重启后照着放回去。"""
    with zipfile.ZipFile(backup, "w", zipfile.ZIP_DEFLATED) as z:
        for n in writes:
            if (ws / n).is_file():
                z.writestr(zipfile.ZipInfo(n), (ws / n).read_bytes(), zipfile.ZIP_DEFLATED)
    return {n: None if data is None else digest(data) for n, data in writes.items()}


def write(ws: Path, writes: dict[str, bytes | None], wrote: dict[str, str | None], backup: Path):
    """写进原项目。中途出错（比如文件被别的程序占着）就全部放回去再抛：要么都写，要么都不写。"""
    try:
        for n, data in writes.items():
            _put(_target(ws, n), data)
    except OSError:
        undo(ws, wrote, backup)
        raise


def _put(p: Path, data: bytes | None):
    if data is None:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".orbit-part")
    try:
        tmp.write_bytes(data)
        tmp.replace(p)                      # 要么是旧的，要么是新的，不会只写了一半
    finally:
        tmp.unlink(missing_ok=True)


def undo(ws: Path, wrote: dict[str, str | None], backup: Path) -> tuple[list[str], list[str]]:
    """撤销合并：(放回去的, 合完之后又改过所以没动的)。"""
    back, kept = [], []
    with zipfile.ZipFile(backup) as z:
        had = set(z.namelist())
        for n, mark in wrote.items():
            p = _target(ws, n)
            if (digest(p.read_bytes()) if p.is_file() else None) != mark:
                kept.append(n)
                continue
            _put(p, z.read(n) if n in had else None)
            back.append(n)
    return back, kept
