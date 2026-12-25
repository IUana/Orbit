"""全量扫描知识库（W4 · D22 / D23）：同步 notes / links / spots 三张表，把用户手写笔记转成掌握度证据。

手写笔记（kind='human'）里显式链接或提到的知识点，按内容 hash 去重写入 kind='note' 的证据。
"""
import logging
import time
import uuid
from pathlib import Path

from ...personal.review_filter import is_reviewable_concept, log_rejected
from ...personal.vault import classify, extract_wikilinks, parse_frontmatter, sha256_text
from .mastery import compute_spot_importances, record_mastery_event
from .placeholders import prune
from .prereqs import norm, parse_requires, rebuild_curated

log = logging.getLogger("myagent.vault.index")


class _WallClock:
    @staticmethod
    def time() -> float:
        return time.time()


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
        kind = classify(rel)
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
    dismissed = {str(x).strip().lower() for x in store.kv_get("dismissed_concepts", []) or []}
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
                if s["title"].lower() in dismissed:          # /沉淀 rm 过的：笔记留着，不再进复习池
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

    # D66：先修边以 frontmatter 的 requires 为准，每次扫描全量重建 curated 边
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
