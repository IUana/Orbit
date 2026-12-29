"""跑一段代码（D98 第 4 步）：平时聊天用的小工具。算一算、统计一张表、画张图、转个格式，模型写一小段 Python，在一次性的沙箱里跑。

不用审批，因为它碰不到什么：没有网络（连软件包站也不通），只看得到给它的那几个文件，限时，跑完整个沙箱就删。能给它的文件只有两种：
模型本来就读得到的（学习目录、知识库、它自己前面做出来的），和用户在自己的话里写了路径的，由代码核对。
常用的几个库第一次用到时装一次：装的时候能上网、没有用户的文件，跑的时候反过来，两样从不同时有。
做出来的文件放在 PA_HOME/ext_data/coding/made/ 下，跟一张卡片给用户；图只给人看，不给模型。
"""
import ast
import asyncio
import base64
import contextlib
import io
import os
import re
import secrets
import shutil
import zipfile
from pathlib import Path, PurePosixPath

from ...personal.cards import button, card
from ...personal.ext import Tool, ToolError, params
from ...progress import report_progress
from ...tools import External, truncate
from .merge import bad_name
from .pack import is_secret_file
from .view import size
from .work import DEPS_KV

HOME = Path("run-code")                 # 装好的库记在这个“项目”名下，和编码任务的依赖一起管：30 天没用就删
LIBS = ("numpy", "pandas", "openpyxl", "matplotlib")
NEEDS = {*LIBS, "PIL", "dateutil", "mpl_toolkits"}      # 用到哪些名字算要用这套库
MARK = "1 " + " ".join(LIBS)            # 换了库、换了装法就改开头的数字，会重装
INSTALL = f"""set -e; rm -f /deps/ok; get-uv; uv venv -q --clear /deps/venv; uv pip install -q --only-binary :all: {' '.join(LIBS)}
MPLCONFIGDIR=/deps/mpl python -c 'import matplotlib.font_manager, numpy, openpyxl, pandas'; rm -rf /deps/cache; printf '%s' '{MARK}' > /deps/ok"""
FILES, ONE, ALL = 10, 20 * 2**20, 50 * 2**20            # 一次最多给几个文件、一个多大、一共多大
SECONDS, LONGEST = 60, 300
KEEP = 30 * 86400                       # 做出来的文件留多久
IMAGES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp"}
# 能带回来的：打开就是看内容的。网页、脚本、程序不带：双击会运行，也可能把内容发出去
BACK = {*IMAGES, ".csv", ".tsv", ".txt", ".md", ".json", ".xlsx", ".docx", ".pptx", ".pdf", ".ics", ".tex", ".bib", ".yaml", ".yml", ".xml", ".srt"}

ABOUT = ("在断网的沙箱里跑一段 Python，返回它打印的内容。要精确计算、统计用户给的表格或数据、画图、转格式时用它，不要心算。"
         "files 是给它看的文件（学习目录里的，或者用户在话里写了路径的），代码里直接用文件名打开；别的文件它看不到，也上不了网。"
         "能用标准库和 numpy、pandas、openpyxl、matplotlib。要看的结果用 print 打出来；要交给用户的存到当前目录（表格、图片、文本），画图存成 png，不要 plt.show()。"
         "每次都从头开始，上一次的变量和文件不在。改项目里的代码不用它。")


def imported(code: str) -> set[str]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):       # 让它自己跑出错来：那边的报错更清楚
        return set()
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    return {n.split(".")[0] for n in names}


def named(path: Path, said: list[str]) -> bool:
    """用户在自己的话里写了这个文件：完整的路径，或者文件夹的路径加文件名。"""
    flat = lambda s: str(s).replace("/", "\\").lower()
    words = flat("\n".join(said))
    whole = lambda p: re.search(re.escape(flat(p).rstrip("\\")) + r"\\?(?![\\a-z0-9_.-])", words)
    return bool(whole(path) or whole(path.parent) and path.name.lower() in words)


class Snippets:
    def __init__(self, orbit, make_box):
        self.orbit, self.make_box, self.folder = orbit, make_box, orbit.data / "made"
        self.installing = orbit.opts.setdefault("libs_lock", asyncio.Lock())
        self.open = orbit.opts.get("open") or (getattr(os, "startfile", None) if orbit.online else None)        # 测试里不会真的弹窗口

    def tool(self) -> Tool:
        return Tool("run_code", ABOUT, params(["code"], code="string", files={"type": "array", "items": {"type": "string"}}, timeout="integer"),
                    self.run, outside=True, resume=lambda saved: "")          # 断在一半：沙箱是一次性的，再跑一遍就是

    # ---------------- 给它看哪些文件 ----------------
    def _given(self, files) -> tuple[bytes, bool]:
        """(zip, 里面有没有外面来的文件)。"""
        cfg, buf, seen, total, outside = self.orbit.cfg, io.BytesIO(), set(), 0, False
        roots = [Path(r).resolve() for r in (*cfg.notes_roots, *([cfg.vault] if cfg.vault else []))]
        said = [t["text"] for t in self.orbit.session.user_turns()[-6:]]
        if len(files) > FILES:
            raise ToolError(f"一次最多给 {FILES} 个文件")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for text in files:
                p = Path(str(text).strip().strip('"\''))
                if str(p).startswith("\\\\"):
                    raise ToolError(f"{p} 在别的电脑上，读不了")
                p = next((c for c in ([p] if p.is_absolute() else [r / p for r in roots]) if c.is_file()), p)
                real = p.resolve()
                mine, notes = real.is_relative_to(self.folder.resolve()), any(real.is_relative_to(r) for r in roots)
                if is_secret_file(real.name) or real.is_relative_to(cfg.home.resolve()) and not (mine or notes):
                    raise ToolError(f"{p.name} 不能给：是放密钥的文件，或者是 Orbit 自己的数据")
                if not (mine or notes or p.is_absolute() and named(p, said)):
                    raise ToolError(f"不能给 {text}：它不在学习目录里，用户也没有在话里写过它的路径。请用户把完整路径发过来，不要自己猜。")
                if not real.is_file():
                    raise ToolError(f"没有这个文件：{text}")
                if (n := real.stat().st_size) > ONE or (total := total + n) > ALL:
                    raise ToolError(f"{p.name} 有 {size(n)}，太大了：一个最多 {size(ONE)}，一共最多 {size(ALL)}")
                if bad_name(p.name) or p.name.lower() in seen:
                    raise ToolError(f"{p.name} 和另一个文件重名，分两次跑" if p.name.lower() in seen else f"{p.name} 这个文件名用不了")
                seen.add(p.name.lower())
                outside |= not notes
                z.writestr(zipfile.ZipInfo(p.name), real.read_bytes(), zipfile.ZIP_DEFLATED)
        return buf.getvalue(), outside

    # ---------------- 跑 ----------------
    async def run(self, code: str, files: list | None = None, timeout: int = SECONDS) -> str:
        given, outside = self._given(files or [])
        timeout, need = min(max(int(timeout), 1), LONGEST), MARK if imported(code) & NEEDS else ""
        box = lambda: self.make_box(f"once-{secrets.token_hex(6)}", HOME)
        told, data = await box().once(code, given, timeout, need)
        if told.get("install"):
            await self._install()
            told, data = await box().once(code, given, timeout, need)
        if need:
            kv = self.orbit.store
            kv.kv_set(DEPS_KV, {**(kv.kv_get(DEPS_KV) or {}), str(HOME): self.orbit.clock.time()})
        try:
            text = truncate(str(told["text"]).strip()) or "（什么也没有打印）"
            head = f"[跑了 {timeout} 秒还没完，停掉了]" if told["code"] is None else f"[退出码 {int(told['code'])}，用了 {float(told['seconds']):.1f} 秒]"
            out = f"{head}\n{text}{await self._keep(told, data)}"
        except (KeyError, TypeError, ValueError, AttributeError, zipfile.BadZipFile):       # 里面的代码把回来的东西改坏了
            raise ToolError("沙箱里回来的结果看不懂，当作没有跑成") from None
        return External(out) if outside else out

    async def _install(self):
        async with self.installing:
            box = self.make_box("once-libs", HOME)
            report_progress("第一次用表格和画图的库，先装一次，以后就不用了")
            try:
                out = await box.shell(INSTALL, 1200)
            finally:
                await box.drop()
            if not out.rstrip().endswith("[exit code 0]"):
                raise ToolError(f"{'、'.join(LIBS)} 要先从网上装一次，没有装成：{out[-400:]}\n只用标准库的代码照样能跑，换个写法，或者过会儿再试。")

    # ---------------- 做出来的文件 ----------------
    async def _keep(self, told: dict, data: bytes) -> str:
        """存好、给用户一张卡片，返回告诉模型的话。文件名是里面的代码定的，不能信。"""
        kept, left = {}, {str(n): str(w) for n, w in dict(told.get("skipped") or {}).items()}
        id_ = f"{self.orbit.clock.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist()[:20]:
                name = info.orig_filename
                if why := bad_name(name) or (PurePosixPath(name).suffix.lower() not in BACK and "只带回表格、图片和文本") or (info.file_size > ONE and "太大"):
                    left[name] = why
                    continue
                path = self.folder / id_ / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(z.read(info))
                with contextlib.suppress(OSError):              # 当成下载来的文件：Office 会先用只读的方式打开
                    Path(f"{path}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n") if os.name == "nt" else None
                kept[name] = info.file_size
        note = f"\n没有带回来的文件：{'；'.join(f'{n[:60]}（{w}）' for n, w in list(left.items())[:5])}" if left else ""
        if not kept:
            return note
        where, listed = self.folder / id_, "、".join(f"{n}（{size(s)}）" for n, s in kept.items())
        body = f"{listed}\n放在 {where}，留 30 天，要一直留着就另存一份。"
        shown = {**card("做好的文件", body, button("在文件夹里看", kind="coding_made", action="open", id=id_)), "local": {"made": id_}}
        ok = await self.orbit.show_card(shown, f"做好的文件：{body}")
        return (f"{note}\n做出来的文件：{listed}，放在 {where}。" + ("用户会在你这条回复后面看到一张卡片，能直接打开。" if ok else "把位置告诉用户。")
                + ("图你自己看不到，不要说图里看出了什么。" if any(PurePosixPath(n).suffix.lower() in IMAGES for n in kept) else ""))

    def _find(self, id_) -> Path:
        where = self.folder / str(id_)
        if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", str(id_)) or not where.is_dir():
            raise ToolError("这份文件不在了，可能过了 30 天已经删掉")
        return where

    def on_card(self, value: dict) -> dict:
        try:
            where = self._find(value.get("id"))
        except ToolError as e:
            return {"text": str(e)}
        if self.open is None:
            return {"text": f"在 {where}"}
        self.open(str(where))           # 打开的是文件夹，不是里面的文件
        return {"text": "在电脑上打开了文件夹。"}

    def request(self, msg: dict) -> dict:
        """桌面端的卡片里直接显示图。"""
        where, images = self._find(msg.get("id")), []
        for p in sorted(where.rglob("*")):
            if (kind := IMAGES.get(p.suffix.lower())) and p.is_file() and p.stat().st_size <= 8 * 2**20:
                images.append({"name": p.relative_to(where).as_posix(), "src": f"data:image/{kind};base64,{base64.b64encode(p.read_bytes()).decode()}"})
        return {"images": images[:6]}

    def clean(self):
        old = self.orbit.clock.time() - KEEP
        for p in self.folder.iterdir() if self.folder.is_dir() else ():
            if p.is_dir() and p.stat().st_mtime < old:
                shutil.rmtree(p, ignore_errors=True)
