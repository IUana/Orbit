"""扩展的清单（extension.toml）：有哪些扩展、叫什么、有哪些命令和配置文件。只读文本，不运行扩展的代码。

单独一个文件，是因为设置、功能开关和扩展宿主都要看清单，放在宿主里就会互相引用。
"""
import re
import tomllib
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import NamedTuple

BUNDLED_DIR = Path(__file__).resolve().parents[1] / "extensions"
_NAME = re.compile(r"[a-z][a-z0-9_]{1,30}")


class ExtensionError(Exception):
    """扩展加载不了：文本直接给用户看。"""


class Switch(NamedTuple):
    title: str
    commands: tuple[str, ...]
    description: str


@dataclass(frozen=True)
class Manifest:
    name: str
    title: str
    path: Path
    is_bundled: bool
    description: str = ""
    requires: tuple[str, ...] = ()
    commands: dict = field(default_factory=dict)      # {"/trip": "行程规划：……"}，/help 和补全用
    files: dict = field(default_factory=dict)         # {"travel.toml": ("差旅：……", 改了要不要重新加载这个扩展)}，设置页里能整份编辑的配置文件
    # 下面这些只认自带的扩展
    official: bool = False                            # 官方扩展：新用户默认开着；别的都默认关着
    always: bool = False                              # 官方核心：一直开着，/ext 关不掉
    unlisted: str = ""                                # 以前不能单独关的功能：旧的 PA_MODULES 里没写到它时，"on" = 当作开着，写别的名字 = 跟着那一个
    names: dict = field(default_factory=dict)         # {"venue-refresh": "论文池刷新"}：内部名字的中文叫法，写法见 names.py
    switches: dict = field(default_factory=dict)      # {"ledger": Switch}：里面能单独关掉的部分，名字也写在 PA_MODULES 里
    settings: dict = field(default_factory=dict)      # {环境变量名: {label, kind, help, default, choices, module, chat}}，意思见 settings.py 的 Field
    cli: dict = field(default_factory=dict)           # {"trip": "/trip"}：orbit trip … = 在对话里敲 /trip …


def read_manifest(path: Path, *, is_bundled: bool) -> Manifest:
    try:
        d = tomllib.loads((path / "extension.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ExtensionError(f"{path.name}：extension.toml 读不了（{e}）") from e
    if not _NAME.fullmatch(path.name):
        raise ExtensionError(f"{path.name}：目录名只能用小写字母、数字和下划线，字母开头")
    commands, requires = d.get("commands", {}), d.get("requires", [])
    files, live = d.get("files", {}), d.get("live_files", {})       # live_files：每次用都重新读；files：改了要重新加载扩展
    texts = lambda t: isinstance(t, dict) and all(isinstance(v, str) for v in t.values())
    if not all(map(texts, (commands, files, live))) or any(not c.startswith("/") or " " in c for c in commands):
        raise ExtensionError(f"{path.name}：[commands] 要写成 \"/命令\" = \"说明\"，[files] 和 [live_files] 要写成 \"文件名\" = \"说明\"")
    if not isinstance(requires, list) or any(not isinstance(r, str) for r in requires):
        raise ExtensionError(f"{path.name}：requires 要写成 [\"扩展名\"]")
    m = Manifest(path.name, str(d.get("title") or path.name), path, is_bundled, str(d.get("description") or ""), tuple(requires),
                 commands, {**{f: (t, True) for f, t in files.items()}, **{f: (t, False) for f, t in live.items()}})
    if not is_bundled:
        return m
    return replace(m, official=bool(d.get("official") or d.get("always")), always=bool(d.get("always")), unlisted=d.get("unlisted", ""),
                   names=d.get("names", {}), settings=d.get("settings", {}), cli=d.get("cli", {}), switches={
                       k: Switch(s["title"], tuple(s.get("commands", ())), s.get("description", "")) for k, s in d.get("switches", {}).items()})


def scan(root: Path, *, is_bundled: bool) -> tuple[dict[str, Manifest], dict[str, str]]:
    """返回 (清单, 读不了的原因)。一个坏清单不影响别的扩展。"""
    found, bad = {}, {}
    for p in sorted(root.iterdir()) if root.is_dir() else ():
        if (p / "extension.toml").is_file():
            try:
                found[p.name] = read_manifest(p, is_bundled=is_bundled)
            except ExtensionError as e:
                bad[p.name] = str(e)
    return found, bad


@cache
def bundled() -> dict[str, Manifest]:
    """自带扩展的清单，随代码发布，进程里不会变。坏了是代码问题，直接抛。"""
    found, bad = scan(BUNDLED_DIR, is_bundled=True)
    if bad:
        raise ExtensionError("；".join(bad.values()))
    return found
