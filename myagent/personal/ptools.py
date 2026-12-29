"""Personal Agent 自己的工具：学习目录（只读）、写笔记（要审批）。定时任务和提醒的工具在 reminders.py。"""
import difflib
import itertools
import os
import re
import shutil
from pathlib import Path

from ..tools import Tool, ToolError, params, truncate

TEXT_SUFFIXES = {".md", ".txt", ".html", ".py", ".json", ".canvas"}
FORK_DIR = "_forks"     # 写入目录下放“能读不能写”的文件的工作副本
# 学习目录里混着代码项目时不进去的目录：不是笔记，又大又深（pnpm 的 node_modules 里还有断开的链接和超长路径）
SKIP_DIRS = {"node_modules", ".git", "dist", "__pycache__", ".venv", "venv", ".pnpm-store", ".next"}


def fork_name(path: Path) -> str:
    """复制回原目录时用的文件名：Tool_use.canvas → Tool_use_fork.canvas，永远不和原文件同名。"""
    return f"{path.stem}_fork{path.suffix}"


_TAG =re.compile(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", re.S | re.I)


def _plain(path: Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".html":
        text = re.sub(r"\n\s*\n+", "\n\n", _TAG.sub(" ", text))
    return text


def walk_files(root: Path, *, keep: set[str] = frozenset()):
    """逐个给出 root 下的文件，跳过 SKIP_DIRS（keep 里点名要的除外）。
    不用 Path.rglob：它碰到一个打不开的子目录（断开的链接、超过 260 字符的路径）就整个抛 FileNotFoundError，
    12-22 起学习目录里多了一个前端项目，search_notes / list_notes 就全都用不了。os.walk 默认跳过打不开的目录。"""
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP_DIRS or d.lower() in keep)
        for name in sorted(files):
            yield Path(base) / name


def _squash(name: str) -> str:
    """只留文字和数字：空格、标点、目录分隔符抄错了，也能认出是同一个名字。"""
    return re.sub(r"[\W_]+", "", name).lower()


def near_names(path: str, roots: list[Path], limit: int = 3) -> list[Path]:
    """名字和 path 最像的几个文件。为什么（12-24 issue）：文件叫“Personal Agent 的定义….md”，模型抄路径时把空格写成了反斜杠，
    报错只说文件不存在，它就告诉用户是路径给错了。整条相对路径和只看文件名各比一次，取像的那个。"""
    p = Path(path)
    rel = next((p.relative_to(r) for r in roots if p.is_absolute() and p.is_relative_to(r)), Path(p.name) if p.is_absolute() else p)
    wants = {_squash(str(rel.with_suffix(""))), _squash(p.stem)} - {""}
    scored = []
    for r in roots:
        for f in walk_files(r):
            if f.suffix.lower() not in TEXT_SUFFIXES:
                continue
            names = {_squash(str(f.relative_to(r).with_suffix(""))), _squash(f.stem)} - {""}
            best = 0.0
            for m in (difflib.SequenceMatcher(None, "", n) for n in names):
                for w in wants:
                    m.set_seq1(w)
                    if m.real_quick_ratio() > max(best, 0.7) and m.quick_ratio() > max(best, 0.7):
                        best = max(best, m.ratio())
            if best >= 0.7:
                scored.append((-best, str(f), f))
    return [f for *_, f in sorted(scored)[:limit]]


def glob_regex(pattern: str) -> re.Pattern:
    """glob → 正则，匹配相对路径（/ 分隔，不分大小写）。`**/` 匹配任意层目录（含零层），`*` 不跨目录。"""
    pat, out, i = pattern.strip().replace("\\", "/"), "", 0
    pat = pat.removeprefix("./")
    while i < len(pat):
        if pat.startswith("**/", i):
            out, i = out + r"(?:.*/)?", i + 3
        elif pat.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pat[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pat[i] == "?":
            out, i = out + "[^/]", i + 1
        elif pat[i] == "[" and "]" in pat[i + 2:]:
            end = pat.index("]", i + 2)
            body = pat[i + 1:end].replace("[", r"\[")
            out, i = out + "[" + ("^" + body[1:] if body.startswith("!") else body) + "]", end + 1
        else:
            out, i = out + re.escape(pat[i]), i + 1
    return re.compile(out, re.I)


def make_note_tools(roots: list[Path], write_dir: Path | None, book=None) -> list[Tool]:
    """book（places.FileBook）：哪些文件是 agent 写的、用户后来改没改过。"""
    roots = [r.resolve() for r in roots]

    def find(path: str) -> Path | None:
        p = Path(path)
        candidates = [p.resolve()] if p.is_absolute() else [(r / path).resolve() for r in roots]
        for c in candidates:
            if any(c.is_relative_to(r) for r in roots) and c.is_file():
                return c
        return None

    def resolve(path: str) -> Path:
        if found := find(path):
            return found
        near = near_names(path, roots)
        hint = ("\n名字相近的文件：\n" + "\n".join(f"- {f}" for f in near)
                + "\n先核对是不是把路径抄错了（文件名里的空格不是目录分隔符），别直接说是用户给错了。") if near else ""
        raise ToolError(f"{path} 不在可读的学习目录里，或文件不存在。可读目录: {', '.join(map(str, roots))}{hint}")

    def list_notes(pattern: str = "**/*.md") -> str:
        try:
            rx = glob_regex(pattern)
        except re.error as e:
            raise ToolError(f"看不懂的 glob 模式 {pattern}（{e}）")
        keep = {p.lower() for p in re.split(r"[\\/]", pattern)} & SKIP_DIRS
        found = (f for r in roots for f in walk_files(r, keep=keep) if rx.fullmatch(f.relative_to(r).as_posix()))
        files = list(itertools.islice(found, 200))
        return "\n".join(str(f) for f in files) or "没有匹配的文件。"

    def read_note(path: str, offset: int = 1, limit: int = 400) -> str:
        lines = _plain(resolve(path)).splitlines()
        chunk = lines[offset - 1: offset - 1 + limit]
        rest = len(lines) - (offset - 1 + len(chunk))
        return truncate("\n".join(chunk) + (f"\n... 还有 {rest} 行，用 offset={offset + len(chunk)} 继续读" if rest > 0 else ""))

    def search_notes(query: str, limit: int = 20) -> str:
        hits = []
        for r in roots:
            for f in walk_files(r):
                if f.suffix.lower() not in TEXT_SUFFIXES:
                    continue
                try:            # 单个文件读不了（断开的链接、路径过长、被占用）只跳过它，不让整次搜索失败
                    if f.stat().st_size > 2_000_000:
                        continue
                    text = _plain(f)
                except OSError:
                    continue
                for n, line in enumerate(text.splitlines(), 1):
                    if query.lower() in line.lower():
                        hits.append(f"{f}:{n}: {line.strip()[:160]}")
                        if len(hits) >= limit:
                            return "\n".join(hits)
        return "\n".join(hits) or "没有找到。"

    tools = [
        Tool("list_notes", "列出学习目录里的文件（glob 模式，默认 **/*.md；node_modules、.git、dist 这类目录不列）。", params([], pattern="string"),
             list_notes, read_only=True),
        Tool("read_note", "读学习目录里的一个文件（HTML 会转成纯文本）。path 照用户写的原样填：文件名里可能有空格和标点，不要拆成目录。", params(["path"], path="string",
             offset="integer", limit="integer"), read_note, read_only=True),
        Tool("search_notes", "在学习目录里按关键词搜索，返回 文件:行号: 内容。", params(["query"], query="string",
             limit="integer"), search_notes, read_only=True),
    ]
    if write_dir:
        wdir = write_dir.resolve()

        def write_target(path: str) -> Path:
            """和 read_note 用同一套路径：绝对路径，或相对学习目录（PA_NOTES_ROOTS）；结果必须落在写入目录里。
            为什么（12-11 issue）：写入目录是学习目录的子目录（Learn\\agent-notes），以前 write_note 的相对路径从写入目录算，
            模型照着 read_note 的写法传 agent-notes/x.md，就写成了 agent-notes\\agent-notes\\x.md（11-30 起踩了 4 次）。
            按学习目录解析不在写入目录里时，再按写入目录解析，兼容 Internship/x.md 这种旧写法。"""
            p = Path(path)
            candidates = [p] if p.is_absolute() else [r / p for r in roots] + [wdir / p]
            for c in candidates:
                c = c.resolve()
                if c.is_relative_to(wdir):
                    return c
            raise ToolError(f"只能写到 {wdir} 下面（path 可以是绝对路径，或和 read_note 一样相对学习目录）")

        def outside_original(path: str) -> Path | None:
            """能读、但在写入目录外的已有文件（比如 Obsidian Vault 里用户自己画的 canvas）：不能直接改，只能改副本。"""
            orig = find(path)
            return None if orig is None or orig.is_relative_to(wdir) else orig

        def working_copy(orig: Path) -> Path:
            """副本按原文件所在学习目录和相对路径放，不同目录的同名文件不会撞。"""
            root = next(r for r in roots if orig.is_relative_to(r))
            return wdir / FORK_DIR / root.name / orig.relative_to(root).parent / fork_name(orig)

        def _write(target: Path, content: str, mode: str):
            with target.open("a" if mode == "append" else "w", encoding="utf-8") as f:
                f.write(content if content.endswith("\n") else content + "\n")

        def write_fork(orig: Path, content: str, mode: str) -> str:
            # 为什么（12-13 issue）：用户让 agent 改 Obsidian Vault 里的 Agent/Tool_use.canvas，write_note 只能写学习笔记目录，
            # agent 只好把整份 JSON 贴进聊天让用户手动替换。现在先把原文件复制进写入目录再改，原文件一个字节都不动；
            # 要放回原目录由 note_copy_back 经用户审批，存成 *_fork 新文件，不覆盖原文件。
            target = working_copy(orig)
            note = ""
            if not target.is_file() or orig.stat().st_mtime > target.stat().st_mtime:
                note = "（原文件比旧副本新，已重新复制）" if target.is_file() else ""
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(orig, target)
            _write(target, content, mode)
            return (f"{orig} 不在可写目录里，原文件没有改动；改好的内容在工作副本 {target}{note}。"
                    f"回复里告诉用户副本的位置，可以自己复制回去；也可以调用 note_copy_back(path=原文件路径)，"
                    f"用户审批后存成同目录下的 {fork_name(orig)}（不覆盖原文件）。")

        def write_note(path: str, content: str, mode: str = "append") -> str:
            # 先按 read_note 的规则找已有文件：在写入目录外就改副本。要先于 write_target 判断，
            # 否则相对路径会被“相对写入目录”的兼容写法接走，在写入目录里另起一个同名新文件
            orig = outside_original(path)
            if orig is not None:
                return write_fork(orig, content, mode)
            target = write_target(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            mine = book is not None and (mode != "append" or not target.exists() or book.mine(target))
            _write(target, content, mode)
            if mine:                        # 往用户的文件后面加一段，不算整个文件是 agent 写的
                book.wrote(target)
            return f"已{'追加到' if mode == 'append' else '写入'} {target}"

        def copy_back_plan(path: str) -> tuple[Path, Path, Path]:
            orig = outside_original(path)
            if orig is None:
                raise ToolError("path 要填原文件（学习目录里、可写目录外的那个文件）的路径，写法和 read_note 一样。")
            src = working_copy(orig)
            if not src.is_file():
                raise ToolError(f"{orig.name} 还没有工作副本：先用 write_note 把改动写进去。")
            return orig, src, orig.with_name(fork_name(orig))

        def note_copy_back(path: str) -> str:
            orig, src, dest = copy_back_plan(path)
            existed = dest.exists()
            shutil.copyfile(src, dest)
            return (f"已{'更新' if existed else '存成'} {dest}；原文件 {orig.name} 没有改动。"
                    "用户看过没问题，可以自己用它替换原文件。")

        def describe_copy_back(args: dict) -> str:
            orig, _, dest = copy_back_plan(str(args.get("path", "")))
            what = "会覆盖上次复制回去的同名 _fork 文件" if dest.exists() else "新文件"
            return f"把改好的副本复制回原目录，存成 {dest.name}（{what}；原文件 {orig.name} 不动）"

        tools.append(Tool("write_note", f"把复盘、计划等写进笔记目录 {wdir}。path 和 read_note 的写法一样（相对学习目录，"
                          f"或绝对路径），读哪个文件就用哪个 path 写回去。mode=append（默认）或 overwrite。每次都需要用户审批。"
                          f"能读、但不在这个目录里的文件（比如 Obsidian Vault 里的笔记和 canvas）也照常传原路径："
                          f"系统会先复制一份到 {wdir / FORK_DIR} 再改，原文件不动。",
                          params(["path", "content"], path="string", content="string", mode="string"), write_note, outside=True))
        tools.append(Tool("note_copy_back", "write_note 改的是可写目录外文件的副本时，用它把副本复制回原文件所在目录，"
                          "存成 原名_fork.扩展名（不覆盖原文件）。path 填原文件路径。每次都需要用户审批；"
                          "用户不要的话，就告诉他副本在哪、让他自己复制。",
                          params(["path"], path="string"), note_copy_back, describe=describe_copy_back, outside=True))
    return tools
