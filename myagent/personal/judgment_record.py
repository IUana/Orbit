"""判断的对账和成绩（D81 ⑧⑪⑫，J5）：判断时写下的预测到期了问用户，按类别算成绩，够好才能放权。

对错只由用户标，Orbit 不给自己打分：模型只能替用户转达（judgment_mark 要引用原话，还要过审批卡片），数字全由代码算。
几条容易让成绩变得好看、但其实没检验到什么的路，都在这里堵上：
- 结论被重判后，旧版还没到期的预测作废（条件变了，再问没有意义），但作废了几条照样显示，不能靠改口躲掉；已经到期的照问。
- “看不出来”不算对也不算错，单独显示。因为用户照着做了才成立的预测，请用户标成这一类。
- 对错加起来不到 ENOUGH 条、或只来自两三件事时，不给比例，只说样本不够。

放权只有一件事：以后这一类判断不用等用户点“开始判断”，出了卡片就直接开始。它不改任何工具的审批档位，
结论照样只是建议，不可撤销的事照样每次都问。够数了只提醒一次，由用户自己开；最近几条变差，代码自动收回。
"""
import json

from ..tools import ToolError
from .judgments import CATEGORIES

RESULTS = {"right": "对", "wrong": "错", "unclear": "看不出来"}
MAX_ASK, ASK_TIMES = 3, 3           # 晚间最多问几条；同一条问过几个晚上没理就不再问，留在判断页
ENOUGH, MIN_TOPICS = 10, 5          # 至少几条有对错、来自几件不同的事，才谈得上成绩（同一件事的几条预测是连着对错的）
RELAX_AT = 0.8                      # 对的比例到这里才提醒可以放宽
RECENT, RECENT_MIN = 5, 3           # 最近 5 条里对的少于 3 条就自动收回
AUTO_KV, HINT_KV = "judgment_auto", "judgment_auto_hint"
UNCLEAR_HINT = "如果是因为你照着做了才成立，标“看不出来”。"

_JOIN = ("SELECT p.*, j.question, j.category, j.version FROM judgment_predictions p JOIN judgments j ON j.id = p.judgment_id")


def parse_result(text) -> str | None:
    t = str(text or "").strip().lower()
    return next((k for k, v in RESULTS.items() if t in (k, v)), {"对了": "right", "错了": "wrong", "看不出": "unclear"}.get(t))


# ---------------- 预测的一生：写下 → 到期 → 用户标；中途重判就作废 ----------------
def track(store, topic: int, judgment_id: int, predictions: list[dict], today: str):
    """存一版判断时调用（在同一个事务里）。维持原判时预测原样带过来，沿用旧的那一行；其余没到期的作废。"""
    keep = {(x["text"], x["due"]) for x in predictions}
    have = set()
    for r in store.db.execute("SELECT * FROM judgment_predictions WHERE topic = ? AND result IS NULL", (topic,)).fetchall():
        if (r["text"], r["due"]) in keep:
            have.add((r["text"], r["due"]))
            store.db.execute("UPDATE judgment_predictions SET judgment_id = ? WHERE id = ?", (judgment_id, r["id"]))
        elif r["due"] > today:
            store.db.execute("UPDATE judgment_predictions SET result = 'void' WHERE id = ?", (r["id"],))
    done = {(r["text"], r["due"]) for r in store.db.execute("SELECT text, due FROM judgment_predictions WHERE topic = ? AND result IS NOT NULL"
                                                             " AND result != 'void'", (topic,))}
    for x in predictions:
        k = (x["text"], x["due"])
        if k not in have and k not in done:
            have.add(k)
            store.db.execute("INSERT INTO judgment_predictions(topic, judgment_id, text, due) VALUES (?, ?, ?, ?)", (topic, judgment_id, *k))


def backfill(store, clock):
    """J5 之前存下的判断只把预测写在正文里：开机时补进表，只补现行的那一版。"""
    today = clock.now().strftime("%Y-%m-%d")
    rows = store.db.execute("SELECT id, topic, body_json FROM judgments j WHERE valid_to IS NULL AND NOT EXISTS"
                            " (SELECT 1 FROM judgment_predictions p WHERE p.topic = j.topic)").fetchall()
    with store.db:
        for r in rows:
            track(store, r["topic"], r["id"], json.loads(r["body_json"])["predictions"], today)


def due(store, clock) -> list[dict]:
    """到期、还没标的，早到期的在前。"""
    today = clock.now().strftime("%Y-%m-%d")
    return [dict(r) for r in store.db.execute(f"{_JOIN} WHERE p.result IS NULL AND p.due <= ? ORDER BY p.due, p.id", (today,))]


def of_topic(store, topic: int) -> dict[tuple, dict]:
    """(文字, 到期日) → 那一行。详情页和文字版用来在预测后面写上标了什么。"""
    return {(r["text"], r["due"]): dict(r) for r in store.db.execute("SELECT * FROM judgment_predictions WHERE topic = ? ORDER BY id", (topic,))}


def result_label(row: dict | None, today: str) -> str:
    if row is None or (row["result"] is None and row["due"] > today):
        return ""
    if row["result"] == "void":
        return "没到期就重新判断了，作废"
    return f"你标的：{RESULTS[row['result']]}" if row["result"] else "到期了，等你标"


def check_mark(store, clock, prediction_id, result) -> tuple[dict, str]:
    try:
        r = store.db.execute(f"{_JOIN} WHERE p.id = ?", (int(prediction_id),)).fetchone()
    except (TypeError, ValueError):
        r = None
    if r is None:
        raise ToolError(f"没有预测 {prediction_id}。编号在晚间消息和判断页里。")
    res = parse_result(result)
    if res is None:
        raise ToolError("只能标 对 / 错 / 看不出来。")
    if r["result"] == "void":
        raise ToolError("这条预测没到期就重新判断了，已经作废，不用标。")
    if r["due"] > clock.now().strftime("%Y-%m-%d"):
        raise ToolError(f"这条预测 {r['due']} 才到期，到时候再标。")
    return dict(r), res


def mark(store, clock, prediction_id, result) -> dict:
    """用户标对错；标错了可以重标。返回 {row, result, tightened}。"""
    row, res = check_mark(store, clock, prediction_id, result)
    with store.db:
        store.db.execute("UPDATE judgment_predictions SET result = ?, marked_at = ? WHERE id = ?", (res, clock.time(), row["id"]))
        store.log("judgment_mark", None, row["result"], res, "owner", f"prediction:{row['id']}")
    return {"row": row, "result": res, "tightened": _tighten(store, row["category"])}


def marked_text(res: dict) -> str:
    text = f"已标「{RESULTS[res['result']]}」：{res['row']['text']}（判断 #{res['row']['topic']}）"
    if res["tightened"]:
        text += f"\n「{CATEGORIES[res['row']['category']]}」最近几条对得少，自动开始已经关掉，以后还是等你点。"
    return text


# ---------------- 成绩 ----------------
def record(store, clock) -> list[dict]:
    today = clock.now().strftime("%Y-%m-%d")
    rows = [dict(r) for r in store.db.execute(f"{_JOIN} ORDER BY p.marked_at, p.id")]
    follow = {}
    for r in store.db.execute("SELECT source FROM decisions WHERE status != 'retracted'"):
        link = json.loads(r["source"] or "{}").get("judgment")
        if link and link.get("followed") is not None:
            follow.setdefault(link["category"], []).append(link["followed"])
    auto, out = store.kv_get(AUTO_KV) or {}, []
    for cat, label in CATEGORIES.items():
        mine = [r for r in rows if r["category"] == cat]
        n = {k: sum(r["result"] == k for r in mine) for k in (*RESULTS, "void")}
        told = [r for r in mine if r["result"] in ("right", "wrong")]
        topics, recent = len({r["topic"] for r in told}), told[-RECENT:]
        bad = len(recent) == RECENT and sum(r["result"] == "right" for r in recent) < RECENT_MIN
        enough = len(told) >= ENOUGH and topics >= MIN_TOPICS
        out.append({"category": cat, "label": label, **n, "told": len(told), "topics": topics, "enough": enough,
                    "rate": n["right"] / len(told) if enough else None, "slipping": bad,
                    "waiting": sum(r["result"] is None and r["due"] <= today for r in mine),
                    "upcoming": sum(r["result"] is None and r["due"] > today for r in mine),
                    "followed": sum(follow.get(cat, [])), "not_followed": sum(not x for x in follow.get(cat, [])),
                    "can_relax": enough and not bad and n["right"] >= RELAX_AT * len(told), "auto": bool(auto.get(cat))})
    return out


def record_line(r: dict) -> str:
    """一类判断的成绩，一句话。样本不够时明说，不给比例。"""
    if not r["told"] and not r["unclear"]:
        text = f"{r['label']}：还没有标过对错的预测"
    else:
        text = f"{r['label']}：对 {r['right']} 条，错 {r['wrong']} 条，看不出来 {r['unclear']} 条"
        text += f"，对的占 {r['rate']:.0%}" if r["enough"] else f"（样本不够，要 {ENOUGH} 条有对错、来自 {MIN_TOPICS} 件事才算比例）"
    rest = [f"{r[k]} 条{w}" for k, w in (("waiting", "等你标"), ("upcoming", "没到期"), ("void", "因重新判断作废")) if r[k]]
    if r["followed"] or r["not_followed"]:
        rest.append(f"你的相关决定里 {r['followed']} 次照做、{r['not_followed']} 次没照做")
    if r["auto"]:
        rest.append("已放权：不用等你点就开始判断")
    return text + ("；" + "，".join(rest) if rest else "")


def has_record(r: dict) -> bool:
    return bool(r["told"] or r["unclear"] or r["waiting"] or r["upcoming"] or r["void"] or r["followed"] or r["not_followed"] or r["auto"])


def format_record(store, clock) -> str:
    rows = [r for r in record(store, clock) if has_record(r)]
    if not rows:
        return "还没有成绩：每次判断会写下几条带日期的预测，到期了在晚间问你对不对，标过的才算数。"
    return "**判断成绩**（对错都是你标的）\n" + "\n".join(f"- {record_line(r)}" for r in rows)


# ---------------- 放权 ----------------
def parse_category(text) -> str | None:
    t = str(text or "").strip().lower()
    return next((k for k, v in CATEGORIES.items() if t and (t == k or t in v)), None)


def set_auto(store, clock, category: str, on: bool) -> str:
    """只有用户能调（/判断 auto、判断页的按钮），没有对应的模型工具。"""
    r = next((x for x in record(store, clock) if x["category"] == category), None)
    if r is None:
        raise ToolError("类别只有 科研 / 项目。")
    if on and not r["can_relax"]:
        raise ToolError(f"还不能放权。{record_line(r)}。要样本够、对的占 {RELAX_AT:.0%} 以上，而且最近没有变差。")
    _save_auto(store, category, on)
    return (f"好，「{r['label']}」以后不用等你点，出了卡片就直接开始判断。结论仍然只是建议；最近 {RECENT} 条对的少于 {RECENT_MIN} 条会自动收回。"
            if on else f"好，「{r['label']}」以后还是等你点了再判断。")


def _save_auto(store, category: str, on: bool):
    store.kv_set(AUTO_KV, {**(store.kv_get(AUTO_KV) or {}), category: on})
    with store.db:
        store.log("judgment_auto", None, None, "on" if on else "off", "owner", category)


def _tighten(store, category: str) -> bool:
    """标完一条就看最近几条：变差了就收回放权，并且以后重新够格时可以再提醒一次。"""
    if not (store.kv_get(AUTO_KV) or {}).get(category):
        return False
    recent = store.db.execute(f"{_JOIN} WHERE j.category = ? AND p.result IN ('right', 'wrong') ORDER BY p.marked_at DESC, p.id DESC LIMIT ?",
                              (category, RECENT)).fetchall()
    if len(recent) < RECENT or sum(r["result"] == "right" for r in recent) >= RECENT_MIN:
        return False
    _save_auto(store, category, False)
    store.kv_set(HINT_KV, {**(store.kv_get(HINT_KV) or {}), category: False})
    return True


def auto_start(store, permission: str, p: dict) -> bool:
    """这张卡片能不能不等用户点：这一类放了权、权限模式是标准、而且用户给过条件（一条都没有时先让他补）。"""
    return permission == "standard" and bool(p["facts"]) and bool((store.kv_get(AUTO_KV) or {}).get(p["category"]))


# ---------------- 晚间消息里的一段 ----------------
def evening_items(store, clock) -> dict:
    """今晚要问的预测和要不要提醒放权。只读；真的发出去了才由 mark_asked 记一次。"""
    hinted = store.kv_get(HINT_KV) or {}
    return {"predictions": [r for r in due(store, clock) if r["asked"] < ASK_TIMES][:MAX_ASK],
            "relax": [r for r in record(store, clock) if r["can_relax"] and not r["auto"] and not hinted.get(r["category"])]}


def evening_section(items: dict) -> str | None:
    lines = []
    if items["predictions"]:
        lines += ["**⚖️ 之前判断时写下的预测到期了，对不对？**"]
        for r in items["predictions"]:
            lines += [f"- {r['text']}（判断 #{r['topic']}：{r['question']}）", f"  → `/判断 mark {r['id']} 对`，也可以标 `错` 或 `看不出来`"]
        lines += ["", UNCLEAR_HINT + "直接回复我也行。"]
    for r in items["relax"]:
        lines += ["", f"**⚖️ {record_line(r)}。** 想让我以后不等你点就开始判断，发 `/判断 auto {r['label']} on`；不想就不用理，我不会再提。"]
    return "\n".join(lines).strip() or None


def evening_card(text: str, items: dict) -> dict | None:
    """飞书上每条预测带三个按钮。本机渠道一张卡只能点一次，不用这张卡，在判断页上标。"""
    if not items["predictions"]:
        return None
    elements = [{"tag": "markdown", "content": text}]
    for r in items["predictions"]:
        elements += [{"tag": "hr"}, {"tag": "markdown", "content": r["text"]},
                     {"tag": "action", "actions": [
                         {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": "default",
                          "value": {"kind": "judgment_mark", "prediction_id": r["id"], "action": key}} for key, label in RESULTS.items()]}]
    return {"config": {"wide_screen_mode": True}, "header": {"title": {"tag": "plain_text", "content": "晚间消息"}}, "elements": elements}


def mark_asked(store, items: dict):
    with store.db:
        store.db.executemany("UPDATE judgment_predictions SET asked = asked + 1 WHERE id = ?", [(r["id"],) for r in items["predictions"]])
    if items["relax"]:
        store.kv_set(HINT_KV, {**(store.kv_get(HINT_KV) or {}), **{r["category"]: True for r in items["relax"]}})
