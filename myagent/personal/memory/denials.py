"""否认（D74 ⑥）：用户说“这条推断不对”之后，别过几天换个说法又推出来。

只针对推断：归纳层（reflection）和 /dream 的画像提案。事实是用户原话抽出来的，错了用改写或停用，不进这里。
否认 = 停用那条归纳 + 在 memory_denials 里存它的文本和向量。之后归纳和 /dream 每产出一条，代码拿向量和所有否认比，
余弦相似度 ≥ DENY_SIM 就挡掉（记 DENIED 事件、命中计数 +1）。不调模型；阈值由 eval/denials.py 的同义改写用例定。
用户 /memory enable 恢复那条归纳，视为改主意，否认一起撤掉。
"""
import numpy as np

# 挡住的余弦相似度阈值，和归纳去重同一档。12-16 eval/denials.py：同义改写挡住 17/24，“同句式换对象”误挡 2/24；
# 误挡只少一条可再推的归纳，漏挡要用户再否认一次，所以偏向多挡。换了向量模型要重跑那个评测。
DENY_SIM = 0.85


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(v))
    return v / n if n else v


async def deny(store, embedder, mem_id: int, *, reason: str = "", actor: str = "user") -> dict:
    m = store.get(mem_id)
    if m is None or m["text"] == "[已遗忘]":
        raise ValueError(f"记忆 {mem_id} 不存在。")
    if m["kind"] != "reflection":
        raise ValueError("只有推断（归纳）能标“不对”；事实请用 /memory edit 改写或 /memory disable 停用。")
    if store.db.execute("SELECT 1 FROM memory_denials WHERE memory_id = ?", (mem_id,)).fetchone():
        raise ValueError(f"推断 {mem_id} 已经否认过了。")
    row = store.db.execute("SELECT embedding FROM memories WHERE id = ?", (mem_id,)).fetchone()
    vec = np.frombuffer(row["embedding"], dtype=np.float32) if row and row["embedding"] else (await embedder.embed([m["text"]]))[0]
    store.disable(mem_id, actor=actor, reason=reason or "用户否认这条推断")
    with store.db:
        cur = store.db.execute("INSERT INTO memory_denials(memory_id, text, embedding, space, reason, created_at)"
                               " VALUES (?, ?, ?, ?, ?, ?)",
                               (mem_id, m["text"], _unit(vec).tobytes(), m.get("space"), reason, store.clock.time()))
        store.log("DENY", mem_id, m["text"], None, actor, reason or None)
    return {"id": cur.lastrowid, "memory_id": mem_id, "text": m["text"]}


def retract(store, mem_id: int) -> int:
    """用户恢复了那条归纳：否认一起撤掉。返回撤掉几条。"""
    with store.db:
        return store.db.execute("DELETE FROM memory_denials WHERE memory_id = ?", (mem_id,)).rowcount


def blocked_by(store, vec, *, threshold: float = DENY_SIM) -> dict | None:
    """和这条候选最像、且超过阈值的否认；没有就 None。"""
    rows = store.db.execute("SELECT id, memory_id, text, embedding FROM memory_denials").fetchall()
    if not rows:
        return None
    q = _unit(vec)
    best, best_sim = None, -1.0
    for r in rows:
        d = np.frombuffer(r["embedding"], dtype=np.float32)
        if d.shape != q.shape:          # 换过向量模型的旧否认比不了，跳过（不误挡）
            continue
        sim = float(d @ q)
        if sim > best_sim:
            best, best_sim = r, sim
    if best is None or best_sim < threshold:
        return None
    return {"id": best["id"], "memory_id": best["memory_id"], "text": best["text"], "sim": round(best_sim, 3)}


def check(store, text: str, vec, *, actor: str, threshold: float = DENY_SIM) -> bool:
    """产出推断前调用：被某条否认挡住就记 DENIED、命中计数 +1，返回 True。"""
    hit = blocked_by(store, vec, threshold=threshold)
    if hit is None:
        return False
    with store.db:
        store.db.execute("UPDATE memory_denials SET hits = hits + 1 WHERE id = ?", (hit["id"],))
        store.log("DENIED", hit["memory_id"], hit["text"], text, actor, f"和已否认的推断相似度 {hit['sim']}")
    return True


def list_denials(store) -> list[dict]:
    return [dict(r) for r in store.db.execute(
        "SELECT id, memory_id, text, space, reason, created_at, hits FROM memory_denials ORDER BY id DESC")]
