"""Spot 疑问追踪与 7 天搁置提醒（W4 · D27）。"""
import uuid

from ..review_filter import is_reviewable_concept


def add_question(store, clock, *, spot_id: str, text: str, qid: str | None = None) -> str:
    """在指定 spot 下登记一条未决疑问。"""
    now = clock.time()
    question_id = qid or f"q-{uuid.uuid4().hex[:8]}"
    with store.db:
        store.db.execute(
            "INSERT OR REPLACE INTO questions(id, spot_id, text, status, created_at, touched_at, snooze_until)"
            " VALUES (?, ?, ?, 'open', ?, ?, NULL)",
            (question_id, spot_id, text.strip(), now, now),
        )
    return question_id


def resolve_question(store, clock, qid: str) -> bool:
    with store.db:
        cur = store.db.execute(
            "UPDATE questions SET status = 'resolved', touched_at = ? WHERE id = ?",
            (clock.time(), qid),
        )
        return cur.rowcount > 0


def close_question(store, clock, qid: str) -> bool:
    with store.db:
        cur = store.db.execute(
            "UPDATE questions SET status = 'closed', touched_at = ? WHERE id = ?",
            (clock.time(), qid),
        )
        return cur.rowcount > 0


def snooze_question(store, clock, qid: str, *, days: int = 7) -> bool:
    now = clock.time()
    with store.db:
        cur = store.db.execute(
            "UPDATE questions SET snooze_until = ?, touched_at = ? WHERE id = ?",
            (now + days * 86400.0, now, qid),
        )
        return cur.rowcount > 0


def list_questions(store, *, spot_id: str | None = None, status: str | None = "open") -> list[dict]:
    clauses, args = [], []
    if spot_id is not None:
        clauses.append("q.spot_id = ?")
        args.append(spot_id)
    if status is not None:
        clauses.append("q.status = ?")
        args.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        f"SELECT q.*, s.title AS spot_title FROM questions q"
        f" LEFT JOIN spots s ON s.id = q.spot_id{where} ORDER BY q.created_at ASC"
    )
    return [dict(r) for r in store.db.execute(sql, args)]


def list_shelved_questions(store, clock, *, min_days: float = 7.0) -> list[dict]:
    """返回搁置超过 min_days 天且未处于改期静默期内的 open 疑问。"""
    now = clock.time()
    cutoff = now - min_days * 86400.0
    sql = (
        "SELECT q.*, s.title AS spot_title FROM questions q"
        " LEFT JOIN spots s ON s.id = q.spot_id"
        " WHERE q.status = 'open' AND (q.snooze_until IS NULL OR q.snooze_until <= ?)"
        " AND COALESCE(q.touched_at, q.created_at) <= ?"
        " ORDER BY COALESCE(q.touched_at, q.created_at) ASC"
    )
    rows = [dict(r) for r in store.db.execute(sql, (now, cutoff))]
    return [r for r in rows if not r.get("spot_title") or is_reviewable_concept(r["spot_title"])]
