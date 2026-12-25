"""把知识点写成 Spots/ 下的一篇笔记，同时登记进 spots 表。"""
import logging
from pathlib import Path

from ...personal.review_filter import is_reviewable_concept, log_rejected
from ...personal.vault import safe_write_vault_file
from .mastery import compute_spot_importances

log = logging.getLogger("myagent.vault.notes")


def write_spot(vault_root: Path, store, clock, rel_path: str, content: str, *, note_id: str, title: str) -> dict:
    """写时校验（最后一道防线）：标题必须是可复习概念，否则既不落盘也不进 spots 表，
    避免磁盘上出现 Spots/PA_HOME.md 再被 scan_vault 捡回图谱。"""
    if not is_reviewable_concept(title):
        log_rejected(title, where="write_spot", logger=log)
        return {"written": False, "reason": "not_reviewable", "rel_path": rel_path, "title": title}
    res = safe_write_vault_file(vault_root, store, rel_path, content, note_id=note_id, kind="spot", title=title)
    if res["written"]:
        now = clock.time()
        with store.db:
            store.db.execute(
                "INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen,"
                " lapses, importance, created_at) VALUES (?, ?, ?, 0, 1.0, NULL, ?, ?, 0, 1.0, ?)"
                " ON CONFLICT(id) DO UPDATE SET title = excluded.title, path = excluded.path, last_seen = excluded.last_seen",
                (note_id, title[:200], res["rel_path"], now, now, now),
            )
        compute_spot_importances(store)
    return res
