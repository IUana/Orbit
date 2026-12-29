"""Spot 掌握度与间隔重复模型（W4 · D25 / D26 / 不变量 3）。

核心边界：
- level ∈ {0, 1, 2, 3} 由 raw / review / note 三类可信证据抬高；exposure（如深读论文笔记、浏览）只更新 last_seen，
  绝不抬高 level 或延长半衰期 h；
- 半衰期模型 R = 2^(-Δt / h)，R 降至 TARGET_R=0.7 时到期；答对 h 翻倍（hard ×1.2，easy ×3），忘了 h 减半（下限 1 天）。

D67 起 level 能降：只有测验（kind='review'）在 k 级题型上答错 / 看了答案时，level 降到 min(level, k−1)。
对话原话证据（后台分类器）不降 level，只缩半衰期——随口一句话的分类可能不准，测验才是受控的测量；
它抬 level 时复述 / 解释类最多到 2，只有“真的用在代码 / 实验里”（applied_in_code）能到 3。

D93：掌握度可以由剩下的事件从头重放出来（rebuild），所以作废一条、改判一条都不用猜“原来是多少”。
记分和重放都走 advance，改换算规则只改这一处。
"""
import math

from ...llm import parse_json
from ...personal.memory.text import squeeze
from ...personal.review_filter import filter_reviewable
from ...personal.rules import allowed
from .misconceptions import add_misconception
from .placeholders import PRACTISED
from .questions import add_question

TARGET_R = 0.7
MIN_HALF_LIFE = 1.0
GRADE_MULTIPLIERS = {"hard": 1.2, "good": 2.0, "easy": 3.0}
PROBE = "probe:"                # 摸底作答的 source 前缀（D95）
KNOWN_HALF_LIFE = 14.0          # 还没学就能独立答对：以前学会的，记得牢，约 7 天后才到期
EVIDENCE_MAP = {
    "recalled_definition": ("hard", 1),
    "answered_correctly": ("good", 2),
    "explained_own_words": ("good", 2),
    "applied_in_code": ("easy", 3),
    "asked_again_basic": ("again", 0),
    "said_forgot": ("again", 0),
}

# D67：测验题型 → 答对最多能证明到的 level
QTYPE_LEVEL = {"recall": 1, "explain": 2, "apply": 3, "transfer": 3}
QTYPE_LABEL = {"recall": "复述", "explain": "解释", "apply": "应用", "transfer": "迁移"}
RESULTS = ("correct", "partial", "incorrect", "skipped")


def grade_answer(result: str, hint_level: int, qtype: str, *, probe: bool = False) -> tuple[str, int, int | None] | None:
    """测验作答 → (grade, level_evidence, drop_to)。离散换算表（D67 ④），D25 的半衰期模型不动：
    无提示答对 good / 题型级；1 次提示答对 hard / 题型级；2 次提示答对或 partial hard / 题型级−1；
    看过答案（3 级提示）或答错 again，level 降到题型级−1。skipped 不改状态，返回 None。
    probe（D95）：摸底只有没用提示就答对才算，别的都返回 None：这一步还没学，答不上来不是忘了。"""
    if result == "skipped":
        return None
    k = QTYPE_LEVEL[qtype]
    if probe:
        return ("easy", k, None) if result == "correct" and not hint_level else None
    hint_level = max(0, min(3, int(hint_level)))
    if result == "incorrect" or hint_level >= 3:
        return "again", 0, k - 1
    if result == "partial" or hint_level == 2:
        return "hard", k - 1, None
    if hint_level == 1:
        return "hard", k, None
    return "good", k, None

SPOT_EVIDENCE_PROMPT = """你是个人学习助理的掌握度证据分类器。
下面提供了用户刚在对话中亲口说的话 <user_turns>（不包含助手讲解），以及已有的知识概念表 <spots>。

请只根据用户自己的发言判断：用户对哪些已有 spot 展示了理解或遗忘证据？
evidence_type 只能选以下之一：
- recalled_definition：复述了定义或基本概念（level 1，hard）
- explained_own_words：用自己的话清晰解释了原理或回答正确（level 2，good）
- answered_correctly：正确答出了关键要点（level 2，good）
- applied_in_code：在代码、实验或实际排查中正确应用了该概念（level 3，easy）
- asked_again_basic：对基础概念仍然困惑或再次发问（level 0，again）
- said_forgot：明确表示忘了或不记得（level 0，again）
- stated_misconception：用户以陈述语气说出了关于该概念的具体错误认识（不是提问、不是假设、不是转述别人的观点）。
  此时 misconception 字段用一句话写出这个错误认识（如“以为奖励模型在推理时也要运行”），否则为 null

要求：
1. quote 必须是 <user_turns> 中用户原话的逐字子串，不得编造或改写。
2. 如果用户暴露了具体的未解决疑问，可在 question 字段简要写出（否则为 null）。
3. 助手讲得再清楚也不算用户掌握。没有证据就输出 {"evidences": []}。

只输出 JSON：{"evidences": [{"spot_id": "...", "evidence_type": "...", "quote": "...", "question": null, "misconception": null}]}"""


def retention(half_life_days: float, last_review: float | None, now: float) -> float:
    """计算当前记忆保留率 R = 2^(-Δt / h)。从未复习过返回 0.0。"""
    if last_review is None:
        return 0.0
    h = max(MIN_HALF_LIFE, float(half_life_days or MIN_HALF_LIFE))
    dt_days = max(0.0, (float(now) - float(last_review)) / 86400.0)
    return 2.0 ** (-dt_days / h)


def compute_due(last_review: float, half_life_days: float) -> float:
    """计算 R 衰减到 TARGET_R(0.7) 时的到期时间戳。"""
    h = max(MIN_HALF_LIFE, float(half_life_days or MIN_HALF_LIFE))
    return float(last_review) + h * math.log2(1.0 / TARGET_R) * 86400.0


def advance(state: dict, *, grade: str, level_evidence: int, ts: float, drop_to: int | None = None, source: str = "") -> dict:
    """一条证据之后的掌握度（纯函数）。drop_to 只给测验的 again 用（D67 ⑤）：level = min(level, drop_to)；其他证据只升不降。
    source 是摸底时，半衰期至少给到 KNOWN_HALF_LIFE。"""
    level, h = int(state["level"] or 0), max(MIN_HALF_LIFE, float(state["half_life_days"] or MIN_HALF_LIFE))
    if drop_to is not None and grade == "again":
        level = min(level, max(0, int(drop_to)))
    else:
        level = max(level, min(3, max(0, int(level_evidence or 0))))
    out = {**state, "level": level, "half_life_days": h, "lapses": int(state["lapses"] or 0)}
    if grade == "again":
        out.update(half_life_days=max(MIN_HALF_LIFE, h * 0.5), lapses=out["lapses"] + 1)
    elif grade in GRADE_MULTIPLIERS:
        out["half_life_days"] = max(h * GRADE_MULTIPLIERS[grade], KNOWN_HALF_LIFE if source.startswith(PROBE) else 0.0)
    else:
        return out                               # 手写笔记这类：只抬 level，不算复习过
    return {**out, "last_review": ts, "due": compute_due(ts, out["half_life_days"])}


STATE = ("level", "half_life_days", "last_review", "due", "lapses")


def replay(store, spot_id: str) -> dict | None:
    """只用还算数的事件，从头算一遍掌握度。不写库。"""
    spot = store.db.execute("SELECT path, created_at FROM spots WHERE id = ?", (spot_id,)).fetchone()
    if spot is None:
        return None
    # 起点和新建知识点时一样：有笔记的当天就到期，占位的等学过再说
    state = {"level": 0, "half_life_days": 1.0, "last_review": None, "due": spot["created_at"] if spot["path"] else None, "lapses": 0}
    for e in store.db.execute("SELECT * FROM mastery_events WHERE spot_id = ? AND kind != 'exposure' AND voided_at IS NULL"
                              " ORDER BY ts, id", (spot_id,)):
        conv = grade_answer(e["result"], e["hint_level"] or 0, e["qtype"]) if e["qtype"] and e["result"] else None
        state = advance(state, grade=e["grade"], level_evidence=e["level_evidence"], ts=e["ts"], drop_to=conv[2] if conv else None,
                        source=e["source"] or "")
    return state


def rebuild(store, spot_id: str) -> dict | None:
    """把重放的结果写回知识点。不提交：和“作废哪一条”放在同一个事务里，由调用方提交。"""
    state = replay(store, spot_id)
    if state is not None:
        store.db.execute(f"UPDATE spots SET {', '.join(f'{k} = ?' for k in STATE)} WHERE id = ?", (*(state[k] for k in STATE), spot_id))
    return state


def record_mastery_event(
    store,
    clock,
    *,
    spot_id: str,
    kind: str,
    grade: str = "none",
    level_evidence: int = 0,
    quote: str = "",
    source: str = "",
    qtype: str | None = None,
    hint_level: int | None = None,
    result: str | None = None,
    drop_to: int | None = None,
) -> dict:
    """写入掌握度事件并按严格证据边界更新 spots 表数值（换算规则在 advance）。"""
    if kind not in ("raw", "review", "note", "exposure"):
        raise ValueError(f"不支持的证据类型 kind={kind}")
    if grade not in ("again", "hard", "good", "easy", "none"):
        raise ValueError(f"不支持的评分 grade={grade}")

    row = store.db.execute("SELECT * FROM spots WHERE id = ?", (spot_id,)).fetchone()
    if not row:
        raise ValueError(f"找不到 spot: {spot_id}")

    now = clock.time()
    if kind == "exposure":
        # D26 / 避坑 6：深读或接触只刷新 last_seen，绝不抬高 level 或半衰期
        with store.db:
            store.db.execute("UPDATE spots SET last_seen = ? WHERE id = ?", (now, spot_id))
            store.db.execute(
                "INSERT INTO mastery_events(ts, spot_id, kind, grade, level_evidence, quote, source)"
                " VALUES (?, ?, 'exposure', 'none', 0, ?, ?)",
                (now, spot_id, quote[:300], source[:120]),
            )
        return {
            "spot_id": spot_id,
            "kind": kind,
            "level": int(row["level"] or 0),
            "half_life_days": max(MIN_HALF_LIFE, float(row["half_life_days"] or MIN_HALF_LIFE)),
            "due": row["due"],
            "last_seen": now,
        }

    new = advance({k: row[k] for k in STATE}, grade=grade, level_evidence=level_evidence, ts=now, drop_to=drop_to, source=source)
    with store.db:
        store.db.execute(
            "UPDATE spots SET level = ?, half_life_days = ?, last_review = ?, due = ?, last_seen = ?, lapses = ?"
            " WHERE id = ?",
            (new["level"], new["half_life_days"], new["last_review"], new["due"], now, new["lapses"], spot_id),
        )
        event_id = store.db.execute(
            "INSERT INTO mastery_events(ts, spot_id, kind, grade, level_evidence, quote, source, qtype, hint_level, result)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, spot_id, kind, grade, int(level_evidence), quote[:300], source[:120], qtype, hint_level, result),
        ).lastrowid
    return {"event_id": event_id, "spot_id": spot_id, "kind": kind, "grade": grade, **new}


def compute_spot_importances(store) -> dict[str, float]:
    """根据入链数、current_focus 命中和未决疑问数，确定性重算所有 spot 的 importance。"""
    focus_block = store.block("current_focus")
    focus_text = (focus_block["value"] if focus_block else "").lower()
    spots = [dict(r) for r in store.db.execute("SELECT id, title FROM spots")]
    scores: dict[str, float] = {}
    with store.db:
        for sp in spots:
            sid = sp["id"]
            in_links = store.db.execute(
                "SELECT COUNT(*) FROM links WHERE dst_id = ?", (sid,)
            ).fetchone()[0]
            open_q = store.db.execute(
                "SELECT COUNT(*) FROM questions WHERE spot_id = ? AND status = 'open'", (sid,)
            ).fetchone()[0]
            focus_hit = 1.0 if sp["title"].lower() in focus_text and sp["title"].strip() else 0.0
            imp = round(1.0 + 1.0 * in_links + 2.0 * focus_hit + 1.5 * open_q, 4)
            store.db.execute("UPDATE spots SET importance = ? WHERE id = ?", (imp, sid))
            scores[sid] = imp
    return scores


def _graded_as(answered, turns: list[dict], quote: str, spot_id: str) -> dict | None:
    """这句原话是不是已经作为测验作答、给这个知识点算过分了（D93 ①）。同样的话在测验之外也说过就不算；
    一段话横跨几句、对不上是哪句时，只要其中有这道题的作答就当算过：少记一条证据比同一句话算两次好。"""
    if answered is None:
        return None
    hits = [t for t in turns if quote in str(t.get("text") or "")]
    rows = [answered(t) for t in hits or turns]
    same = [r for r in rows if r and r["spot_id"] == spot_id]
    return same[-1] if same and (not hits or len(same) == len(rows)) else None


def same_words(a: str, b: str) -> bool:
    """两段摘录是不是同一句话：一段包含另一段（忽略空白和标点）。"""
    a, b = squeeze(a), squeeze(b)
    return bool(a and b) and (a in b or b in a)


async def extract_spot_evidence_from_turns(
    llm,
    store,
    clock,
    *,
    user_turns: list[dict],
    source: str = "",
    answered=None,
) -> list[dict]:
    """只读用户原话（user_turns）抽取掌握度证据；强制校验 quote 是用户原话子串。

    answered(turn)：这句话是哪道测验题的作答（见 answers.lookup），不是就返回 None。测验已经给这个知识点算过分，
    这里不再从同一句话里算第二次；它说到的别的知识点照记。"""
    if not user_turns:
        return []
    spots = filter_reviewable([dict(r) for r in store.db.execute("SELECT id, title, level FROM spots")])
    if not spots:
        return []

    raw_texts = [str(t.get("text") or "") for t in user_turns if str(t.get("text") or "").strip()]
    if not raw_texts:
        return []
    joined_raw = "\n".join(raw_texts)
    spots_desc = "\n".join(f"- {s['id']}: {s['title']} (level={s['level']})" for s in spots)
    raw = await llm.complete(
        [
            {"role": "system", "content": SPOT_EVIDENCE_PROMPT},
            {"role": "user", "content": f"<spots>\n{spots_desc}\n</spots>\n\n<user_turns>\n{joined_raw}\n</user_turns>"},
        ],
        json_mode=True,
    )
    data = parse_json(raw)
    applied: list[dict] = []
    valid_ids = {s["id"] for s in spots}
    for ev in data.get("evidences", []):
        if not isinstance(ev, dict):
            continue
        sid = str(ev.get("spot_id") or "")
        etype = str(ev.get("evidence_type") or "")
        quote = str(ev.get("quote") or "").strip()
        if sid not in valid_ids or (etype not in EVIDENCE_MAP and etype != "stated_misconception"):
            continue
        # 必须能在用户原话里逐字核对到 quote，杜绝模型幻觉或从助手话里偷渡证据
        if not quote or quote not in joined_raw:
            continue
        if etype == "stated_misconception":
            # D68：对话里发现的误解先记 suspected，等测验确认；它不是掌握度证据，不动 level / h
            desc = str(ev.get("misconception") or "").strip()
            quiz = _graded_as(answered, user_turns, quote, sid)
            if quiz and (quiz["targets"] or same_words(quote, quiz["wrong"])):
                continue                         # 这道题本来就在考这个误解，或者测验已经从这句话里记过了
            if desc:
                m = add_misconception(store, clock, spot_id=sid, text=desc, quote=quote, source="chat")
                if m:
                    applied.append({"spot_id": sid, "misconception": m["id"], "status": m["status"]})
            continue
        grade, lvl = EVIDENCE_MAP[etype]
        if not _graded_as(answered, user_turns, quote, sid):
            applied.append(record_mastery_event(
                store, clock, spot_id=sid, kind="raw", grade=grade, level_evidence=lvl, quote=quote, source=source
            ))
        q_text = ev.get("question")              # 没想通的疑问不是分数，测验里说的也照记
        if q_text and str(q_text).strip():
            add_question(store, clock, spot_id=sid, text=str(q_text).strip())
    return applied


def select_review_questions(store, clock, *, limit: int = 3) -> list[dict]:
    """筛选 R<=0.7 或到期的 spot，按 importance*(1-R) 排序并生成最多 3 道复习题。"""
    now = clock.time()
    # 与早报共用同一个推荐过滤器：脏概念（PA_* 环境变量、路径、工具名、配置项）不进入复习题。
    # D77：路径里还没练过的占位知识点不算“到期”。
    rows = allowed(store, "review", filter_reviewable([dict(r) for r in store.db.execute(f"SELECT * FROM spots WHERE {PRACTISED}")]))
    due_list: list[tuple[float, float, dict]] = []
    for sp in rows:
        r_val = retention(sp["half_life_days"], sp["last_review"], now)
        is_due = (sp["due"] is not None and float(sp["due"]) <= now) or r_val <= TARGET_R
        if is_due:
            score = (float(sp.get("importance") or 1.0) + 1.0) * (1.0 - r_val)
            # D68：有待确认 / 未纠正误解的 spot 优先复习
            if store.db.execute("SELECT 1 FROM misconceptions WHERE spot_id = ? AND status IN ('suspected','active')",
                                (sp["id"],)).fetchone():
                score *= 1.5
            due_list.append((score, r_val, sp))
    due_list.sort(key=lambda x: x[0], reverse=True)

    prompts = []
    for _, r_val, sp in due_list[:limit]:
        lvl = int(sp.get("level") or 0)
        if lvl <= 1:
            q = f"请回忆「{sp['title']}」的核心定义与它在安全/系统中的作用。"
        elif lvl == 2:
            q = f"请用自己的话解释「{sp['title']}」的工作机制和局限性。"
        else:
            q = f"结合你的项目或具体攻击场景，说明如何应用或绕过「{sp['title']}」。"
        prompts.append({
            "spot_id": sp["id"],
            "title": sp["title"],
            "level": lvl,
            "retention": round(r_val, 3),
            "question": q,
        })
    return prompts
