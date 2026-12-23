"""Obsidian Vault 索引器、frontmatter/wikilink 解析与 agent_hash 权限边界（W4 · D22 / D23 / 不变量 8）。

核心规则：
1. agent 只能写入 Spots/、Papers/、Playbooks/、MOC/、Research/ 五个目录，其余手写笔记只读索引；
2. 每次 agent 写入时同步记录 agent_hash；发现磁盘 SHA-256 与 agent_hash 不一致立即翻转为 owner='human' 并禁止覆写；
3. 只从显式 [[wikilink]] 建立 links 边，允许 dst_id 为空的悬空链接；
4. 手写笔记（kind='human'）中显式链接或提及的 spot，按内容 hash 去重写入 kind='note' 的掌握度证据。
"""
import hashlib
import logging
import re
import time
import uuid
from pathlib import Path

from ..review_filter import is_reviewable_concept, log_rejected
from .mastery import compute_spot_importances, record_mastery_event

log = logging.getLogger("myagent.vault.index")

AGENT_DIRS = ("Spots", "Papers", "Playbooks", "MOC", "Research")   # D73 加 Research（研究卡片）
_FM_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.S)
_WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")


class _WallClock:
    @staticmethod
    def time() -> float:
        return time.time()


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


def _classify_rel_path(rel_path: str) -> str:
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


def _resolve_links_for_note(store, src_id: str, wikilinks: list[str]):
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
    clock=None,
) -> dict:
    """带目录白名单与 agent_hash 护栏的安全写入。"""
    norm_rel, target = _check_agent_rel_path(vault_root, rel_path)
    now = (clock or _WallClock).time()

    # 写时校验（最后一道防线）：spot 标题必须是可复习概念，否则既不落盘也不进 spots 表。
    # 放在写文件之前，避免磁盘上出现 Spots/PA_HOME.md 再被 scan_vault 捡回图谱。
    if kind == "spot" and not is_reviewable_concept(title):
        log_rejected(title, where="safe_write_vault_file", logger=log)
        return {"written": False, "reason": "not_reviewable", "path": str(target),
                "rel_path": norm_rel, "title": title}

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
        if kind == "spot":
            store.db.execute(
                "INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen,"
                " lapses, importance, created_at) VALUES (?, ?, ?, 0, 1.0, NULL, ?, ?, 0, 1.0, ?)"
                " ON CONFLICT(id) DO UPDATE SET title = excluded.title, path = excluded.path, last_seen = excluded.last_seen",
                (note_id, title[:200], norm_rel, now, now, now),
            )
    _resolve_links_for_note(store, note_id, extract_wikilinks(content))
    if kind == "spot":
        compute_spot_importances(store)
    return {"written": True, "path": str(target), "rel_path": norm_rel, "note_id": note_id}


def scan_vault(vault_root: Path, store, clock=None) -> dict:
    """全量扫描 PA_VAULT：同步 notes/links/spots，校验 agent_hash，把人类手写笔记转化为 spot 证据。"""
    root = Path(vault_root)
    if not root.exists():
        return {"notes": 0, "links": 0, "dangling_links": 0, "human_owned": 0, "note_evidences": 0}
    clk = clock or _WallClock
    now = clk.time()

    existing = {
        r["path"]: dict(r)
        for r in store.db.execute("SELECT path, note_id, kind, title, hash, agent_hash, owner FROM notes")
    }
    scanned: list[dict] = []
    alias_to_id: dict[str, str] = {}

    for md_file in sorted(root.rglob("*.md")):
        rel = md_file.relative_to(root).as_posix()
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        text = md_file.read_text(encoding="utf-8", errors="replace")
        disk_hash = sha256_text(text)
        mtime = md_file.stat().st_mtime
        meta, body = parse_frontmatter(text)
        kind = _classify_rel_path(rel)
        prev = existing.get(rel)

        title = str(meta.get("title") or md_file.stem).strip()
        note_id = str(meta.get("id") or (prev["note_id"] if prev else ""))
        if not note_id and kind == "spot":      # D77 ③：用户自己建的同名笔记认领路径里的占位知识点，作答记录接着算
            held = store.db.execute("SELECT id FROM spots WHERE path IS NULL AND lower(title) = lower(?)", (title,)).fetchone()
            note_id = held["id"] if held else ""
        note_id = note_id or f"{kind}:{uuid.uuid4().hex[:8]}"
        if kind == "human":
            owner = "human"
            agent_hash = None
        elif prev is None:
            owner = "human"
            agent_hash = None
        elif prev["owner"] == "human" or (prev["agent_hash"] and prev["agent_hash"] != disk_hash):
            owner = "human"
            agent_hash = prev["agent_hash"]
        else:
            owner = "agent"
            agent_hash = prev["agent_hash"]

        wikilinks = extract_wikilinks(body or text)
        aliases = meta.get("aliases") if isinstance(meta.get("aliases"), list) else []
        scanned.append({
            "rel": rel,
            "note_id": note_id,
            "kind": kind,
            "title": title,
            "hash": disk_hash,
            "agent_hash": agent_hash,
            "mtime": mtime,
            "owner": owner,
            "wikilinks": wikilinks,
            "aliases": aliases,
            "text": text,
            "meta": meta,
        })
        alias_to_id[title.lower()] = note_id
        alias_to_id[md_file.stem.lower()] = note_id
        for al in aliases:
            if str(al).strip():
                alias_to_id[str(al).strip().lower()] = note_id

    seen_paths = {s["rel"] for s in scanned}
    with store.db:
        for old_path in set(existing) - seen_paths:
            store.db.execute("DELETE FROM notes WHERE path = ?", (old_path,))
        for s in scanned:
            store.db.execute(
                "INSERT INTO notes(path, note_id, kind, title, hash, agent_hash, mtime, owner)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(path) DO UPDATE SET note_id = excluded.note_id, kind = excluded.kind,"
                " title = excluded.title, hash = excluded.hash, agent_hash = excluded.agent_hash,"
                " mtime = excluded.mtime, owner = excluded.owner",
                (s["rel"], s["note_id"], s["kind"], s["title"], s["hash"], s["agent_hash"], s["mtime"], s["owner"]),
            )
            if s["kind"] == "spot":
                # 写时校验：笔记照常索引（用户自己的文件不动），但不把脏名字注册成图谱节点。
                if not is_reviewable_concept(s["title"]):
                    log_rejected(s["title"], where="scan_vault", logger=log)
                    continue
                store.db.execute(
                    "INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen,"
                    " lapses, importance, created_at) VALUES (?, ?, ?, 0, 1.0, NULL, ?, ?, 0, 1.0, ?)"
                    " ON CONFLICT(id) DO UPDATE SET title = excluded.title, path = excluded.path",
                    (s["note_id"], s["title"], s["rel"], now, now, now),
                )

        # 全量重建显式 [[wikilink]] 边
        store.db.execute("DELETE FROM links")
        for s in scanned:
            for wl in s["wikilinks"]:
                dst_id = alias_to_id.get(wl.lower())
                store.db.execute(
                    "INSERT INTO links(src_id, dst_title, dst_id) VALUES (?, ?, ?)",
                    (s["note_id"], wl, dst_id),
                )

    # D66：先修边以 frontmatter 的 requires 为准，每次扫描全量重建 curated 边（循环 import，放函数里）
    from .prereqs import norm, parse_requires, rebuild_curated
    norm_alias = {norm(k): v for k, v in alias_to_id.items()}
    rebuild_curated(store, clk, [(s["note_id"], t) for s in scanned if s["kind"] == "spot"
                                 for t in parse_requires(s["meta"])], norm_alias)

    # 手写笔记（kind='human'）中链接或提及的 spot，按内容 hash 去重产生 kind='note' 证据
    # 占位知识点（D77）不参与：笔记里碰巧出现同一个词，不能算学过
    spot_rows = [dict(r) for r in store.db.execute("SELECT id, title FROM spots WHERE path IS NOT NULL")]
    spot_by_id = {sp["id"]: sp["title"] for sp in spot_rows}
    note_evidences = 0
    for s in scanned:
        if s["kind"] != "human":
            continue
        source_tag = f"note:{s['rel']}:{s['hash'][:12]}"
        mentioned_ids: set[str] = set()
        for wl in s["wikilinks"]:
            target_id = alias_to_id.get(wl.lower())
            if target_id in spot_by_id:
                mentioned_ids.add(target_id)
        lower_text = s["text"].lower()
        for sid, stitle in spot_by_id.items():
            if stitle and stitle.lower() in lower_text:
                mentioned_ids.add(sid)
        for sid in mentioned_ids:
            already = store.db.execute(
                "SELECT 1 FROM mastery_events WHERE spot_id = ? AND source = ?",
                (sid, source_tag),
            ).fetchone()
            if not already:
                record_mastery_event(
                    store,
                    clk,
                    spot_id=sid,
                    kind="note",
                    grade="none",
                    level_evidence=2,
                    quote=f"手写笔记《{s['title']}》包含或链接了 {spot_by_id[sid]}",
                    source=source_tag,
                )
                note_evidences += 1

    from .placeholders import prune
    prune(store)
    compute_spot_importances(store)
    dangling = store.db.execute("SELECT COUNT(*) FROM links WHERE dst_id IS NULL").fetchone()[0]
    total_links = store.db.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    human_owned = sum(1 for s in scanned if s["owner"] == "human")
    return {
        "notes": len(scanned),
        "links": total_links,
        "dangling_links": dangling,
        "human_owned": human_owned,
        "note_evidences": note_evidences,
    }
