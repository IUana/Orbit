"""测验作答的存档、改判和补账（D93）。

- 存档：每次判分记一行 `quiz_answers`，有题面、用户的完整作答、题型、提示次数、结果。题面由代码从会话日志里取，不加模型调用。
- 只算一次：一句话的身份是“哪个会话的第几个事件”。`lookup` 告诉掌握度分类器哪些话是测验作答，已经算过分的不再算第二次。
- 改判：原来那条掌握度事件不删，标上作废时间和原因；掌握度由剩下的事件从头重放（mastery.rebuild）。
  这道题推进过的误解、通过的验收一起退回；后来又被别的题动过的误解不退，以后面那次为准。
- 申诉不是掌握证明：模型要往高改，得从当时的作答里摘一段原话。用户自己敲命令不设门槛，数据是他的。
"""
import json
import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from ...personal.ext import Action, ToolError, params
from ...personal.memory.text import check_verbatim, flat
from ...session import OUTSIDE, Session
from . import misconceptions as mis
from .goal import record_acceptance, withdraw_acceptance
from .mastery import PROBE, QTYPE_LABEL, STATE, grade_answer, rebuild, replay

log = logging.getLogger("myagent.learning")

SCHEMA = """
CREATE TABLE IF NOT EXISTS quiz_answers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER, spot_id TEXT NOT NULL, qtype TEXT NOT NULL, hints INTEGER NOT NULL DEFAULT 0,
  question TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '', session TEXT NOT NULL DEFAULT '', start INTEGER, stop INTEGER,
  graded_ts REAL NOT NULL, result TEXT NOT NULL, verdict TEXT NOT NULL, misconception_json TEXT, goal_id TEXT,
  accepted INTEGER NOT NULL DEFAULT 0, fixes_json TEXT NOT NULL DEFAULT '[]', probe INTEGER NOT NULL DEFAULT 0
)"""
VOID, RESTORE = "void", "restore"
VERDICTS = {"correct": "答对", "partial": "部分对", "incorrect": "答错", "skipped": "跳过", VOID: "已作废"}
RANK = {"incorrect": 0, "partial": 1, "correct": 2}
WORDS = {"对": "correct", "答对": "correct", "正确": "correct", "部分对": "partial", "部分": "partial", "错": "incorrect", "答错": "incorrect",
         "错误": "incorrect", **{v: v for v in RANK}}
QUESTION_MAX, ANSWER_MAX, LIST_MAX = 3000, 3000, 10
OUTSIDE_QUESTION = "（这道题引用了外部内容，没有存题面）"
GONE = "（这里有你让我彻底忘掉的话，不再显示）"
USAGE = "用法：/测验 记录 [编号或知识点] | 作废 <编号> [原因] | 改判 <编号> 对/部分对/错 [原因] | 恢复 <编号>"


# ---------------- 存取 ----------------
def ensure(store) -> None:
    store.db.execute(SCHEMA)
    if not any(c["name"] == "probe" for c in store.db.execute("PRAGMA table_info(quiz_answers)")):      # D93 建的表没有这一列
        store.db.execute("ALTER TABLE quiz_answers ADD COLUMN probe INTEGER NOT NULL DEFAULT 0")


def _rows(store, where: str = "1", args: tuple = ()) -> list[dict]:
    ensure(store)
    return [{**dict(r), "misconception": json.loads(r["misconception_json"] or "null"), "fixes": json.loads(r["fixes_json"])}
            for r in store.db.execute("SELECT a.*, COALESCE(s.title, a.spot_id) AS title FROM quiz_answers a"
                                      f" LEFT JOIN spots s ON s.id = a.spot_id WHERE {where} ORDER BY a.graded_ts, a.id", args)]


def need(store, answer_id) -> dict:
    ref = str(answer_id).lstrip("#")
    rows = _rows(store, "a.id = ?", (int(ref),)) if ref.isdigit() else []
    if not rows:
        raise ToolError(f"没有第 {answer_id} 条测验记录，发 /测验 记录 看编号。")
    return rows[0]


def question_of(events: list[dict], start: int) -> str:
    """题面 = 调完 quiz_next 之后，agent 那一轮的最后一条回复。到用户开口为止；读过外部内容写出来的不存。"""
    parts = []
    for e in events[start:]:
        if e["type"] != "message":
            continue
        m = e["message"]
        if m["role"] == "user" and "raw" in e:
            break
        if m["role"] == "assistant" and str(m.get("content") or "").strip():
            if e.get("tainted"):
                return OUTSIDE_QUESTION
            parts.append((f"（{OUTSIDE}）" if e.get("after_external") else "") + m["content"].strip())
        if m["role"] == "assistant" and not m.get("tool_calls"):
            break
    return "\n\n".join(parts)[:QUESTION_MAX]


def from_log(session, item: dict, quote: str = "") -> dict:
    """这道题在会话日志里的位置、题面和用户说的每一句。出题之后换过会话的（隔天才答）：题面去旧的那份里找，
    作答只认带着 quote 的那句，新会话里别的话和这道题无关。"""
    same, start, events = item.get("session") == session.path.name, int(item.get("asked_at") or 0), session.events
    if not same:
        old = session.path.with_name(Path(item.get("session") or "none").name)
        events = Session(old).events if old.is_file() else []
        start = next((t["at"] for t in reversed(session.user_turns()) if quote and not check_verbatim({"quote": [quote]}, [t["text"]])), 0)
    return {"session": session.path.name, "start": start, "stop": len(session.events),
            "turns": [t["text"] for t in session.user_turns(start)], "question": question_of(events, int(item.get("asked_at") or 0))}


def _clean(store, text: str, limit: int) -> str:
    """命中密钥、公司边界词的整段不存（不变量 10）。"""
    return "" if store.check_write(text) else text[:limit]


def save(store, *, item: dict, where: dict, result: str, ts: float, event_id: int | None, misconception: dict | None, accepted: bool) -> int:
    ensure(store)
    with store.db:
        return store.db.execute(
            "INSERT INTO quiz_answers(event_id, spot_id, qtype, hints, question, answer, session, start, stop, graded_ts, result, verdict,"
            " misconception_json, goal_id, accepted, probe) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, item["spot_id"], item["qtype"], item["hints"], _clean(store, where.get("question") or "", QUESTION_MAX),
             _clean(store, "\n".join(where.get("turns") or []), ANSWER_MAX), where.get("session") or "", where.get("start"), where.get("stop"),
             ts, result, result, json.dumps(misconception, ensure_ascii=False) if misconception else None, item.get("goal_id"),
             int(accepted), int(bool(item.get("probe"))))).lastrowid


def lookup(store, source: str, open_question):
    """给掌握度分类器：answered(turn) → 这句话是哪道测验题的作答，不是就 None。

    分类器答完了才去查：它在后台跑，这段时间里可能刚好判完分。open_question() 是正在等作答的那道题，
    反问、要提示时说的话也算在这道题里。"""
    name, spans = source.removeprefix("session:"), None

    def load() -> list[dict]:
        out = []
        for r in _rows(store, "a.session = ? AND a.start IS NOT NULL", (name,)):
            info = r["misconception"]
            made = mis.get(store, info["id"]) if info and info["created"] else None
            out.append({"spot_id": r["spot_id"], "start": r["start"], "stop": r["stop"],
                        "targets": bool(info and not info["created"]), "wrong": made["quote"] if made else ""})
        q = open_question()
        if q and q.get("session") == name:
            out.append({"spot_id": q["spot_id"], "start": q["asked_at"], "stop": float("inf"),
                        "targets": bool(q.get("misconception_id")), "wrong": ""})
        return out

    def answered(turn: dict) -> dict | None:
        nonlocal spans
        if spans is None:
            spans = load()
        at = turn.get("at")
        return None if at is None else next((s for s in spans if s["start"] <= at < s["stop"]), None)
    return answered


def verdict_of(store, answer_id: int | None) -> str | None:
    """这条作答现在的结论：测验中途改判过的，小结要按改过的说。"""
    r = next(iter(_rows(store, "a.id = ?", (answer_id,))), None) if answer_id else None
    return r["verdict"] if r else None


# ---------------- 改判 ----------------
def _side(verdict: str) -> str | None:
    """对误解来说只有三种：说明他懂了、说明他没懂、不算数。"""
    return "right" if verdict == "correct" else "wrong" if verdict in RANK else None


def _put(store, clock, mid: str, status: str, **times) -> None:
    sets = {"status": status, "touched_at": clock.time(), **times}
    with store.db:
        store.db.execute(f"UPDATE misconceptions SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), mid))


def _move_misconception(store, clock, row: dict, old: str, new: str) -> str:
    info = row["misconception"]
    m = mis.get(store, info["id"]) if info else None
    if m is None or _side(old) == _side(new):
        return ""
    if any(r["misconception"] and r["misconception"]["id"] == m["id"] and _side(r["verdict"])
           for r in _rows(store, "a.spot_id = ? AND a.id > ?", (row["spot_id"], row["id"]))):
        return f"误解「{m['text']}」后来又考过，以后面那次为准，没有动。"
    if info["created"]:
        if _side(new) == "wrong":
            if m["status"] != "dismissed":
                return ""
            _put(store, clock, m["id"], "repairing" if m["repaired_at"] else "active")      # 当时已经讲解过的，接着等验证
            return f"误解「{m['text']}」重新算数。"
        if m["status"] in mis.OPEN:
            _put(store, clock, m["id"], "dismissed")
            return f"从这道题里记下的误解「{m['text']}」也撤掉了。"
        return ""
    before = info["before"]                       # 这道题本来就在考它：先退回考之前，再按新结论走一遍
    _put(store, clock, m["id"], before["status"], repaired_at=before["repaired_at"], resolved_at=before["resolved_at"])
    if _side(new):
        then = SimpleNamespace(time=lambda: row["graded_ts"])                               # 满没满 24 小时，按答题那时算
        mis.after_answer(store, then, m["id"], result=new, hint_level=row["hints"], qtype=row["qtype"],
                         new_misconception=_side(new) == "wrong" and info["again"])
    now = mis.get(store, m["id"])["status"]
    return f"误解「{m['text']}」的状态也跟着改了。" if now != m["status"] else ""


def _day(clock, ts: float | None, fmt: str = "%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(ts, clock.now().tzinfo).strftime(fmt) if ts else "还没排"


def _verdict(row: dict, verdict: str) -> str:
    if verdict == RESTORE:
        return row["result"]
    if verdict not in (*RANK, VOID):
        raise ToolError("verdict 只能是 correct / partial / incorrect / void / restore。")
    return verdict


def fix(store, clock, answer_id, verdict: str, reason: str = "") -> str:
    """改一条作答的结论：旧事件作废、按新结论补一条同一时间的事件，再重放。"""
    row = need(store, answer_id)
    new, old, now = _verdict(row, verdict), row["verdict"], clock.time()
    if new == old:
        raise ToolError(f"第 {row['id']} 条现在就是「{VERDICTS[old]}」，不用改。")
    spot = store.db.execute("SELECT * FROM spots WHERE id = ?", (row["spot_id"],)).fetchone()
    if spot is None:
        raise ToolError(f"「{row['title']}」这个知识点已经不在了，改了也没有分数可算。")
    reason = flat(reason, 200)
    reason = "" if store.check_write(reason) else reason
    note = f"{'作废' if new == VOID else f'改成{VERDICTS[new]}'}" + (f"：{reason}" if reason else "")
    fixes = [*row["fixes"], {"ts": now, "from": old, "to": new, "reason": reason}]
    conv = None if new == VOID else grade_answer(new, row["hints"], row["qtype"], probe=bool(row["probe"]))
    with store.db:
        event = store.db.execute("SELECT * FROM mastery_events WHERE id = ?", (row["event_id"],)).fetchone()
        if event is not None:
            store.db.execute("UPDATE mastery_events SET voided_at = ?, void_reason = ? WHERE id = ?", (now, note, event["id"]))
        event_id = None
        if conv:
            event_id = store.db.execute(
                "INSERT INTO mastery_events(ts, spot_id, kind, grade, level_evidence, quote, source, qtype, hint_level, result)"
                " VALUES (?, ?, 'review', ?, ?, ?, ?, ?, ?, ?)",
                (row["graded_ts"], row["spot_id"], conv[0], conv[1], event["quote"] if event else row["answer"][:300],
                 f"{PROBE if row['probe'] else 'quiz:'}{row['session']}", row["qtype"], row["hints"], new)).lastrowid
        store.db.execute("UPDATE quiz_answers SET event_id = ?, verdict = ?, fixes_json = ? WHERE id = ?",
                         (event_id, new, json.dumps(fixes, ensure_ascii=False), row["id"]))
        after = rebuild(store, row["spot_id"])
    said = [f"第 {row['id']} 条「{row['title']}」从「{VERDICTS[old]}」改成了「{VERDICTS[new]}」。",
            f"掌握度重新算过：等级 {spot['level']} → {after['level']}，半衰期 {spot['half_life_days']:.1f} → {after['half_life_days']:.1f} 天，"
            f"下次复习 {_day(clock, after['due'], '%m-%d')}。",
            _move_misconception(store, clock, row, old, new)]
    if row["accepted"] and new != "correct":
        said.append(withdraw_acceptance(store, clock, row["goal_id"]))
        _accepted(store, row["id"], False)
    elif row["goal_id"] and new == "correct" and not row["accepted"]:
        text, passed = record_acceptance(store, clock, row["goal_id"], result=new, hints=row["hints"])
        said.append(text)
        _accepted(store, row["id"], passed)
    if new != row["result"]:
        said.append(f"改回来：/测验 恢复 {row['id']}")
    return " ".join(x for x in said if x)


def _accepted(store, answer_id: int, value: bool) -> None:
    with store.db:
        store.db.execute("UPDATE quiz_answers SET accepted = ? WHERE id = ?", (int(value), answer_id))


# ---------------- 给人和模型看 ----------------
def _hidden(row: dict, unlisted) -> bool:
    """这道题的作答里有没有用户后来彻底删除的话（D90 的规矩：拿旧对话出来的地方都要绕开）。"""
    return row["start"] is not None and any(a < row["stop"] and row["start"] < b for a, b in unlisted(row["session"]))


def _status(row: dict) -> str:
    return VERDICTS[row["verdict"]] + (f"（原来判{VERDICTS[row['result']]}）" if row["verdict"] != row["result"] else "")


def _hints(row: dict) -> str:
    return "摸底" if row["probe"] else f"用了 {row['hints']} 次提示" if row["hints"] else "没用提示"


def show(store, clock, ref: str = "", *, unlisted=lambda session: []) -> str:
    """ref：编号看一条的全文；知识点名字或者留空，列最近的。"""
    ref = str(ref or "").strip()
    if ref.lstrip("#").isdigit():
        r = need(store, ref)
        gone = _hidden(r, unlisted)
        lines = [f"第 {r['id']} 条「{r['title']}」，{_day(clock, r['graded_ts'])}，{QTYPE_LABEL[r['qtype']]}题，{_hints(r)}，{_status(r)}。",
                 f"题目：{r['question'] or '（没有存下来）'}", f"你的作答：{GONE if gone else r['answer'] or '（没有存下来）'}"]
        lines += [f"{_day(clock, f['ts'])} 从{VERDICTS[f['from']]}改成{VERDICTS[f['to']]}" + (f"：{f['reason']}" if f["reason"] else "") for f in r["fixes"]]
        return "\n".join([*lines, f"判得不对：/测验 作废 {r['id']}，或 /测验 改判 {r['id']} 对/部分对/错。"])
    rows = _rows(store)
    if ref:
        rows = [r for r in rows if ref.lower() in r["title"].lower()]
    if not rows:
        return f"没有「{ref}」的测验记录。" if ref else "还没有测验记录。发 /测验 开始一次。"
    lines = [f"- #{r['id']} {_day(clock, r['graded_ts'])}「{r['title']}」{QTYPE_LABEL[r['qtype']]}题，{_hints(r)}，{_status(r)}" for r in rows[:-LIST_MAX - 1:-1]]
    return "\n".join([f"测验记录（最近 {len(lines)} 条，共 {len(rows)} 条）：", *lines, "看题面和作答：/测验 记录 <编号>。判得不对可以作废或改判。"])


def by_event(store, spot_id: str) -> dict[int, dict]:
    """画像页用：{掌握度事件: 编号和题面}。"""
    return {r["event_id"]: {"answer_id": r["id"], "question": r["question"]} for r in _rows(store, "a.spot_id = ?", (spot_id,)) if r["event_id"]}


# ---------------- 操作 ----------------
def make_actions(store, clock, unlisted) -> list[Action]:
    def check(answer_id, verdict: str, reason: str = "", quote: str = "") -> dict:
        """只在模型调用时查：要说明理由；往高改必须拿得出当时作答里的原话。"""
        row = need(store, answer_id)
        new = _verdict(row, verdict)
        if not flat(reason):
            raise ToolError("reason 要写明哪里判错了。")
        if new in RANK and RANK[new] > RANK.get(row["result"], -1):
            if _hidden(row, unlisted) or not flat(quote) or check_verbatim({"quote": [quote]}, [row["answer"]]):
                raise ToolError("往高改，要从他当时的作答里照抄一段能说明答对了的话（quote）。事后补充的解释不算当时答对；"
                                "拿不出来就改成作废（verdict=void），重新出一道题。")
        return row

    def guard(answer_id=0, verdict="", reason="", quote="", **_):
        check(answer_id, verdict, reason, quote)

    def describe(a: dict) -> str:
        try:
            row = check(a.get("answer_id"), a.get("verdict") or "", a.get("reason") or "", a.get("quote") or "")
        except ToolError as e:
            return f"这次改不了：{e}"
        return (f"把第 {row['id']} 条测验记录「{row['title']}」从「{VERDICTS[row['verdict']]}」改成「{VERDICTS[_verdict(row, a['verdict'])]}」，"
                f"掌握度跟着重算。理由：{flat(a['reason'], 200)}" + (f"\n当时的作答里有这句：{flat(a.get('quote'), 200)}" if a.get("quote") else ""))

    def parse(arg: str) -> dict | None:
        verb, _, rest = arg.strip().partition(" ")
        if verb not in ("作废", "改判", "恢复", "void", "regrade", "restore"):
            return None
        w = rest.split()
        if not w or not w[0].lstrip("#").isdigit():
            raise ToolError(USAGE)
        if verb in ("改判", "regrade"):
            if len(w) < 2 or w[1] not in WORDS:
                raise ToolError(USAGE)
            return {"answer_id": w[0], "verdict": WORDS[w[1]], "reason": " ".join(w[2:])}
        return {"answer_id": w[0], "verdict": VOID if verb in ("作废", "void") else RESTORE, "reason": " ".join(w[1:])}

    def parse_show(arg: str) -> dict | None:
        verb, _, rest = arg.strip().partition(" ")
        return {"ref": rest.strip()} if verb in ("记录", "history") else None

    return [
        Action("quiz_history", "看测验记录：每道题的编号、题型、提示次数、判分结果；ref 填编号就给出题面和用户当时的完整作答，填知识点名字只列它的，留空列最近的。"
               "用户说某道题判得不对时，先用它看原题和原来的作答。", lambda ref="": show(store, clock, ref, unlisted=unlisted),
               params([], ref="string"), "/测验", parse_show, read_only=True),
        Action("quiz_fix", "改一条测验记录的判分，掌握度会从头重算。只在用户说判错了、题目有问题时用。verdict：void 作废（题目有歧义、没答完就判了、"
               "拿不准）、correct / partial / incorrect 改判、restore 恢复成最初的判分。先调 quiz_history 看原来的题面和作答，只按当时的作答判断："
               "用户不满意、或者事后补充了解释，都不等于当时答对。往高改时 quote 照抄当时作答里能说明答对了的一段，代码会核对；拿不出来就作废，再重新出一道。"
               "reason 一句话写哪里判错了。", lambda answer_id, verdict, reason="", quote="": fix(store, clock, answer_id, verdict, reason),
               params(["answer_id", "verdict", "reason"], answer_id="integer", verdict="string", reason="string", quote="string"),
               "/测验", parse, tool_guard=guard, describe=describe),
    ]


# ---------------- 旧库补账 ----------------
def _backup(store) -> None:
    file = next((r["file"] for r in store.db.execute("PRAGMA database_list") if r["name"] == "main"), "")
    bak = Path(f"{file}.bak-before-d93")
    if not file or bak.exists():
        return
    store.db.commit()                             # 有没提交的写入时，备份会一直等下去
    copy = sqlite3.connect(str(bak))
    try:
        store.db.backup(copy)
    finally:
        copy.close()


def _find(events: list[dict], ts: float) -> tuple[int, int] | None:
    """日志里那次判分的位置：(出题之后的第一个事件, 判分之后的第一个事件)。"""
    calls = [(i, c["function"]["name"]) for i, e in enumerate(events) if e["type"] == "message" and e["ts"] <= ts
             for c in e["message"].get("tool_calls") or []]
    stop = next((i for i, name in reversed(calls) if name == "quiz_grade"), None)
    start = next((i for i, name in reversed(calls) if name == "quiz_next" and stop is not None and i < stop), None)
    return None if start is None else (start + 1, stop + 1)


def repair(store, clock, sessions: Path) -> list[dict]:
    """D93 之前判过的分：补上存档，把同一句话重复记的那条作废，再重放。每次启动都看一眼，没有要补的就什么都不做。

    会重复记的只有后台分类器（kind='raw'），所以只动它，测验本身的判分不动。
    重放出来和现在对不上的知识点不改：说明它的分数还有别的来源，重算会丢东西。"""
    ensure(store)
    todo = store.db.execute("SELECT e.* FROM mastery_events e WHERE e.kind = 'review' AND e.source LIKE 'quiz:%' AND e.qtype IS NOT NULL"
                            " AND e.result IS NOT NULL AND e.voided_at IS NULL AND NOT EXISTS (SELECT 1 FROM quiz_answers a WHERE a.event_id = e.id)"
                            " ORDER BY e.ts, e.id").fetchall()
    if not todo:
        return []
    _backup(store)
    logs, twice, done, keep = {}, {}, [], []
    for e in todo:
        name = e["source"].removeprefix("quiz:")
        if name not in logs:
            path = Path(sessions) / name
            logs[name] = Session(path) if re.fullmatch(r"[\w.-]+\.jsonl", name) and path.is_file() else None
        session, where = logs[name], None
        at = _find(session.events, e["ts"]) if session else None
        if at:
            where = {"session": name, "start": at[0], "stop": at[1], "turns": [t["text"] for t in session.user_turns(*at)],
                     "question": question_of(session.events, at[0])}
        said = where["turns"] if where else [e["quote"]]
        since = session.events[at[0]]["ts"] if at else e["ts"]
        for r in store.db.execute("SELECT * FROM mastery_events WHERE kind = 'raw' AND spot_id = ? AND source = ? AND ts >= ? AND voided_at IS NULL",
                                  (e["spot_id"], f"session:{name}", since)):
            if r["quote"] and any(r["quote"] in t for t in said):
                twice.setdefault(e["spot_id"], set()).add(r["id"])
        made = store.db.execute("SELECT * FROM misconceptions WHERE spot_id = ? AND source = 'quiz' AND ABS(created_at - ?) < 2",
                                (e["spot_id"], e["ts"])).fetchone()
        keep.append(dict(item={"spot_id": e["spot_id"], "qtype": e["qtype"], "hints": e["hint_level"] or 0},
                         where=where or {"session": name, "turns": said}, result=e["result"], ts=e["ts"], event_id=e["id"],
                         misconception={"id": made["id"], "created": True} if made else None, accepted=False))
    for spot_id, ids in twice.items():
        spot = store.db.execute("SELECT * FROM spots WHERE id = ?", (spot_id,)).fetchone()
        old = replay(store, spot_id)
        if spot is None or old["level"] != spot["level"] or abs(old["half_life_days"] - spot["half_life_days"]) > 1e-6:
            log.warning("知识点 %s 的掌握度和作答记录对不上，重复的证据没有动", spot_id)
            continue
        with store.db:
            store.db.executemany("UPDATE mastery_events SET voided_at = ?, void_reason = ? WHERE id = ?",
                                 [(clock.time(), "和测验作答是同一句话，重复计分", i) for i in ids])
            new = rebuild(store, spot_id)
        done.append({"spot_id": spot_id, "title": spot["title"], "voided": len(ids), "old": {k: spot[k] for k in STATE}, "new": new})
    for row in keep:                              # 有了存档就算补过，所以最后写：中途断了，下次还会从头来
        save(store, **row)
    log.info("补了 %d 条测验存档，%d 个知识点去掉了重复计分", len(todo), len(done))
    return done
