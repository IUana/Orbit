"""知识库文件（Obsidian Vault）的读写护栏，学习、复盘、科研这些扩展共用（D22 / D23 / 不变量 8）。

1. agent 只能写 Spots/、Papers/、Playbooks/、MOC/、Research/ 五个目录，其余手写笔记只读；
2. 每次写入都记录 agent_hash；磁盘上的内容和它对不上，说明用户改过，立即翻转为 owner='human'，不再覆写；
3. 只从显式 [[wikilink]] 建立 links 边，允许 dst_id 为空的悬空链接；
4. 写入前先出预览卡，草稿存在 kv 的 vault_preview:<id> 里，用户确认了才落盘。
"""
import hashlib
import re
from pathlib import Path

AGENT_DIRS = ("Spots", "Papers", "Playbooks", "MOC", "Research")   # D73 加 Research（研究卡片）
_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_FM_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.S)
_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")


def safe_name(name: str, default: str, limit: int = 80) -> str:
    """标题 → 能当文件名、也能放进 [[双链]] 的名字。"""
    return _BAD_NAME.sub("_", " ".join(str(name).split())).strip(". ")[:limit] or default


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def parse_frontmatter(md_text: str) -> tuple[dict, str]:
    """用标准库解析 Markdown 顶部的 YAML frontmatter，返回 (meta, body)。"""
    m = _FM_RE.match(md_text or "")
    if not m:
        return {}, md_text or ""
    raw_yaml, body = m.group(1), m.group(2)
    meta: dict = {}
    cur_list_key: str | None = None
    for line in raw_yaml.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if cur_list_key and re.match(r"^\s*-\s+", line):
            item = _unquote(re.sub(r"^\s*-\s+", "", line))
            meta[cur_list_key].append(item)
            continue
        cur_list_key = None
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        val = v.strip()
        if not val:
            meta[key] = []
            cur_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [_unquote(x) for x in inner.split(",") if x.strip()] if inner else []
        elif val.lower() in ("true", "false"):
            meta[key] = val.lower() == "true"
        else:
            meta[key] = _unquote(val)
    return meta, body


def render_frontmatter(meta: dict, body: str) -> str:
    lines = ["---"]
    for k, v in meta.items():
        if isinstance(v, list):
            items = ", ".join(f'"{x}"' if " " in str(x) or "[" in str(x) else str(x) for x in v)
            lines.append(f"{k}: [{items}]")
        elif isinstance(v, bool):
            lines.append(f"{k}: {'true' if v else 'false'}")
        else:
            lines.append(f"{k}: {v}")
    lines.append("---")
    body_clean = body.lstrip("\n")
    return "\n".join(lines) + "\n\n" + body_clean


def extract_wikilinks(md_text: str) -> list[str]:
    """提取正文中的所有显式 [[wikilink]] 目标标题（去掉 #锚点 与 |别名，去重保序）。"""
    seen: list[str] = []
    for raw in _WIKILINK_RE.findall(md_text or ""):
        target = raw.split("|", 1)[0].split("#", 1)[0].strip()
        if "/" in target:
            target = target.rsplit("/", 1)[-1].strip()
        if target and target not in seen:
            seen.append(target)
    return seen


def classify(rel_path: str) -> str:
    top = rel_path.split("/", 1)[0]
    return {
        "Spots": "spot",
        "Papers": "paper",
        "Playbooks": "playbook",
        "MOC": "moc",
        "Research": "research",
    }.get(top, "human")


def _check_agent_rel_path(vault_root: Path, rel_path: str) -> tuple[str, Path]:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm or ".." in Path(norm).parts:
        raise PermissionError(f"非法 Vault 路径: {rel_path}")
    top = norm.split("/", 1)[0]
    if top not in AGENT_DIRS:
        raise PermissionError(f"agent 只能写入 {AGENT_DIRS} 目录，禁止写入: {norm}")
    root = Path(vault_root).resolve()
    target = (root / norm).resolve()
    if not target.is_relative_to(root):
        raise PermissionError(f"路径越界: {rel_path}")
    return norm, target


def resolve_links(store, src_id: str, wikilinks: list[str]):
    """为单篇笔记更新 links 表，解析已知目标笔记 ID，未知目标留 dst_id=None（悬空链接）。"""
    rows = store.db.execute("SELECT note_id, title, path FROM notes").fetchall()
    title_map: dict[str, str] = {}
    for r in rows:
        if r["title"]:
            title_map[r["title"].strip().lower()] = r["note_id"]
        stem = Path(r["path"]).stem.lower()
        title_map.setdefault(stem, r["note_id"])

    with store.db:
        store.db.execute("DELETE FROM links WHERE src_id = ?", (src_id,))
        for wl in wikilinks:
            dst_id = title_map.get(wl.strip().lower())
            store.db.execute(
                "INSERT INTO links(src_id, dst_title, dst_id) VALUES (?, ?, ?)",
                (src_id, wl, dst_id),
            )
            if dst_id:
                store.db.execute(
                    "UPDATE links SET dst_id = ? WHERE lower(dst_title) = lower(?) AND dst_id IS NULL",
                    (dst_id, wl),
                )
    with store.db:
        row = store.db.execute("SELECT note_id, title, path FROM notes WHERE note_id = ?", (src_id,)).fetchone()
        if row:
            for alias_name in {row["title"], Path(row["path"]).stem}:
                if alias_name:
                    store.db.execute(
                        "UPDATE links SET dst_id = ? WHERE lower(dst_title) = lower(?) AND dst_id IS NULL",
                        (src_id, alias_name),
                    )


def safe_write_vault_file(
    vault_root: Path,
    store,
    rel_path: str,
    content: str,
    *,
    note_id: str,
    kind: str,
    title: str,
) -> dict:
    """带目录白名单与 agent_hash 护栏的安全写入（不变量 8）。agent 往知识库写任何文件都走这里。"""
    norm_rel, target = _check_agent_rel_path(vault_root, rel_path)

    if target.exists():
        disk_text = target.read_text(encoding="utf-8", errors="replace")
        disk_hash = sha256_text(disk_text)
        row = store.db.execute(
            "SELECT agent_hash, owner FROM notes WHERE path = ?", (norm_rel,)
        ).fetchone()
        if row is None or row["owner"] == "human" or (row["agent_hash"] and row["agent_hash"] != disk_hash):
            if row is not None:
                with store.db:
                    store.db.execute(
                        "UPDATE notes SET hash = ?, owner = 'human' WHERE path = ?",
                        (disk_hash, norm_rel),
                    )
            return {
                "written": False,
                "reason": "owner_human",
                "path": str(target),
                "rel_path": norm_rel,
                "proposal": content,
            }

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    digest = sha256_text(content)
    mtime = target.stat().st_mtime

    with store.db:
        store.db.execute(
            "INSERT INTO notes(path, note_id, kind, title, hash, agent_hash, mtime, owner)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'agent')"
            " ON CONFLICT(path) DO UPDATE SET note_id = excluded.note_id, kind = excluded.kind,"
            " title = excluded.title, hash = excluded.hash, agent_hash = excluded.agent_hash,"
            " mtime = excluded.mtime, owner = 'agent'",
            (norm_rel, note_id, kind, title[:200], digest, digest, mtime),
        )
    resolve_links(store, note_id, extract_wikilinks(content))
    return {"written": True, "path": str(target), "rel_path": norm_rel, "note_id": note_id}


def ensure_knowledge_base(root: Path) -> dict:
    root = Path(root).expanduser()
    created = not root.exists()
    if root.exists() and not root.is_dir():
        raise NotADirectoryError(f"知识库路径不是文件夹：{root}")
    added = []
    for d in AGENT_DIRS:
        p = root / d
        if not p.is_dir():
            p.mkdir(parents=True, exist_ok=True)
            added.append(d)
    return {"root": str(root), "created": created, "added": added}


def discard_preview(store, preview_id: str) -> bool:
    key = f"vault_preview:{preview_id}"
    draft = store.kv_get(key)
    if not draft:
        return False
    draft["status"] = "discarded"
    store.kv_set(key, draft)
    return True
