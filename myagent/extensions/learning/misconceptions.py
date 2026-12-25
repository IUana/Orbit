"""误解追踪（D68）：用户说出的具体错误认识，和 questions（“我不知道什么”）分开。

为什么单独建：疑问是知识缺口，补上就好；误解是“以为自己知道、其实错了”，不纠正会在复习里反复答错，
而且刚听完讲解当场答对并不说明已经改过来。借鉴 Inno Agent learner-state-v2 RFC：清除误解要指明是哪一条，
并且要有隔开一段时间的独立迁移证据。

生命周期全部由代码推进，模型只负责在 quiz_grade 里描述误解、摘抄原话：
- suspected：对话里后台分类器发现的（闲聊里的假设句、反问容易误判），要测验确认；
- active：测验里答错并判出误解，或 suspected 被针对题确认；
- repairing：已经讲解过 / 针对题答对过，等隔天验证；
- resolved：repairing 满 24 小时后，无提示答对一道针对它的迁移题；
- dismissed：suspected 的针对题答对了，说明不是误解。
"""
import uuid

REPAIR_WAIT = 24 * 3600          # repairing 至少等这么久才能出验证题
OPEN = ("suspected", "active", "repairing")
BLOCKING = ("active", "repairing")   # D66：有这两种误解的 spot 在路径里不算达标


def _row(r) -> dict:
    return dict(r) if r is not None else None


def add_misconception(store, clock, *, spot_id: str, text: str, quote: str, source: str) -> dict | None:
    """登记一条误解。测验来的直接 active，对话来的先 suspected。同一 spot 下描述相同的未解决误解不重复登记。
    text 是模型对用户原话的一句话转述，和记忆一样要过写入黑名单（不变量 10）。"""
    text, quote = " ".join(str(text).split())[:200], str(quote).strip()[:300]
    if not text or store.check_write(text) or store.check_write(quote):
        return None
    status = "active" if source == "quiz" else "suspected"
    now = clock.time()
    dup = store.db.execute(
        "SELECT * FROM misconceptions WHERE spot_id = ? AND text = ? AND status IN ('suspected','active','repairing')",
        (spot_id, text)).fetchone()
    if dup:
        if source == "quiz" and dup["status"] == "suspected":
            return set_status(store, clock, dup["id"], "active")
        return dict(dup)
    mid = f"mc-{uuid.uuid4().hex[:8]}"
    with store.db:
        store.db.execute(
            "INSERT INTO misconceptions(id, spot_id, text, quote, status, source, created_at, touched_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (mid, spot_id, text, quote, status, source, now, now))
    return get(store, mid)


def get(store, mid: str) -> dict | None:
    return _row(store.db.execute("SELECT * FROM misconceptions WHERE id = ?", (mid,)).fetchone())


def set_status(store, clock, mid: str, status: str) -> dict | None:
    now = clock.time()
    extra = {"repairing": ", repaired_at = ?", "resolved": ", resolved_at = ?"}.get(status, "")
    args = [status, now] + ([now] if extra else []) + [mid]
    with store.db:
        store.db.execute(f"UPDATE misconceptions SET status = ?, touched_at = ?{extra} WHERE id = ?", args)
    return get(store, mid)


def list_for_spot(store, spot_id: str, statuses=OPEN) -> list[dict]:
    marks = ",".join("?" * len(statuses))
    return [dict(r) for r in store.db.execute(
        f"SELECT * FROM misconceptions WHERE spot_id = ? AND status IN ({marks}) ORDER BY created_at",
        (spot_id, *statuses))]


def list_open(store, statuses=OPEN) -> list[dict]:
    marks = ",".join("?" * len(statuses))
    return [dict(r) for r in store.db.execute(
        f"SELECT m.*, s.title AS spot_title FROM misconceptions m LEFT JOIN spots s ON s.id = m.spot_id"
        f" WHERE m.status IN ({marks}) ORDER BY m.created_at", statuses)]


def ready_to_verify(m: dict, now: float) -> bool:
    """repairing 满 24 小时才出验证题：当场答对只说明刚听懂了讲解。"""
    return m["status"] == "repairing" and now - float(m.get("repaired_at") or m["touched_at"]) >= REPAIR_WAIT


def target_for_quiz(store, spot_id: str, now: float) -> dict | None:
    """这个 spot 这次测验要针对的误解：待确认的、未纠正的、到了验证时间的；repairing 没满 24 小时的不考。"""
    for m in list_for_spot(store, spot_id):
        if m["status"] in ("suspected", "active") or ready_to_verify(m, now):
            return m
    return None


def after_answer(store, clock, mid: str, *, result: str, hint_level: int, qtype: str,
                 new_misconception: bool = False) -> dict | None:
    """针对某条误解出的题判完分之后推进状态（D68 ③）。

    - suspected：答错且又判出同一误解 → active；答对 → dismissed（不是误解）；其他保持；
    - active：答对（任何提示）→ repairing（当场答对只到这一步）；答错保持 active；
    - repairing：无提示答对迁移题且已满 24 小时 → resolved；答错 → active；有提示答对保持 repairing。
    """
    m = get(store, mid)
    if m is None or m["status"] not in OPEN:
        return m
    now = clock.time()
    status = m["status"]
    if result == "skipped":
        return m
    if status == "suspected":
        if result == "correct":
            return set_status(store, clock, mid, "dismissed")
        if new_misconception:
            return set_status(store, clock, mid, "active")
        return m
    if status == "active":
        return set_status(store, clock, mid, "repairing") if result == "correct" else m
    # repairing
    if result == "correct":
        if hint_level == 0 and qtype == "transfer" and ready_to_verify(m, now):
            return set_status(store, clock, mid, "resolved")
        return m
    return set_status(store, clock, mid, "active")


def mark_explained(store, clock, mids) -> None:
    """测验里判出误解后 agent 会当场讲解（提示语要求），下一次 quiz_next 时把这些 active 推到 repairing。"""
    for mid in mids or ():
        m = get(store, mid)
        if m and m["status"] == "active":
            set_status(store, clock, mid, "repairing")


def counts(store) -> dict[str, int]:
    return {r[0]: r[1] for r in store.db.execute(
        "SELECT status, COUNT(*) FROM misconceptions GROUP BY status")}
