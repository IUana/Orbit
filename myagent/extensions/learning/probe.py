"""开始一条学习路径之前先摸底（D95）：用户挑出觉得已经会的步骤，每步考一道解释题，没用提示就答对的不用学。

借用测验的整套流程（quiz.py：题型锁定、原话核对、存档），只有三处不同：不从复述题考起、不给提示、答错不记分。
“说会”不算数，答对才算；挑哪几步由用户说，编号由代码认。
"""
import re

from ...personal.cards import button, card
from ...personal.tasks import get_task
from .paths import active_paths, find_path, path_states
from .quiz import KEY, next_item

ASK = "probe_ask"                     # 清单已经给用户看了，等他说哪些会：{path, session, ts, shown}
ASK_TTL, ASK_SHOWS = 3600, 3          # 清单不在会话日志里，接下来几句话要替模型带上；过了这么久、提过这么多次就算了
ALL = re.compile(r"全部|所有|(?:都|全)(?:测|考|会|要)|^\s*(?:都|全|all)\s*$", re.I)
EXCEPT = re.compile(r"除了?([\d、,，\s和到至~\-]+)")
RANGE = re.compile(r"(\d+)\s*(?:-|–|~|～|到|至)\s*(\d+)|(\d+)")
TAIL = re.compile(r"^(.*?)\s*((?:第?[\d、,，和到至~\-][\d、,，\s和到至~\-步]*|全部|都测|全测)会?)$")


def steps(store, clock, path: dict) -> list[dict]:
    """能摸底的步骤：还没练过的。练过的有作答记录，照平时的测验来。编号和 /路径 show 里的一样。"""
    return [{"no": i, "id": s["id"], "title": s["title"]} for i, s in enumerate(path_states(store, clock, path), 1)
            if s["last_review"] is None and not s["ok"] and not s["blocking"]]


def need_path(store, ref: str) -> dict:
    ref, paths = str(ref or "").strip(), active_paths(store)
    if not paths:
        raise ValueError("没有进行中的学习路径。先发 /路径 <想学的主题> 规划一条。")
    found = find_path(store, ref) if ref else paths[0] if len(paths) == 1 else None
    if found is None:
        raise ValueError((f"没有叫「{ref}」的学习路径。" if ref else "有好几条学习路径，") + "说一下是哪一条：" + "、".join(f"「{t['goal']}」" for t in paths))
    return found


def _need_steps(store, clock, path: dict) -> list[dict]:
    rows = steps(store, clock, path)
    if not rows:
        raise ValueError(f"「{path['goal']}」的步骤都练过了，不用摸底；想再考一遍发 /测验 {path['goal']}。")
    return rows


def pick(said: str, rows: list[dict]) -> list[dict]:
    """用户说的“1、3 会”“2 到 4”“除了 5 都会”“都测”，或者直接说步骤名 → 要考的步骤。"""
    text, chosen = " ".join(str(said or "").split()), set()
    for r in sorted(rows, key=lambda r: -len(r["title"])):          # 先认名字：名字里可能带数字（HTTP/2）
        if r["title"].lower() in text.lower():
            chosen.add(r["no"])
            text = re.sub(re.escape(r["title"]), " ", text, flags=re.I)

    def numbers(s: str) -> set[int]:
        return {n for a, b, one in RANGE.findall(s) for n in (range(int(a), int(b) + 1) if a else (int(one),))}
    if skip := EXCEPT.search(text):
        chosen = {r["no"] for r in rows} - numbers(skip[1]) - chosen
    elif ALL.search(text):
        chosen = {r["no"] for r in rows}
    else:
        chosen |= numbers(text)
    can = {r["no"] for r in rows}
    if bad := sorted(chosen - can):
        raise ValueError(f"第 {'、'.join(map(str, bad))} 步不能摸底（没有这一步，或者已经练过了）。能测的是：{listing(rows)}")
    if not chosen:
        raise ValueError(f"没认出要测哪几步。填编号，比如“1、3”，或者“全部”。能测的是：{listing(rows)}")
    return [r for r in rows if r["no"] in chosen]


def listing(rows: list[dict]) -> str:
    return "；".join(f"{r['no']}. {r['title']}" for r in rows)


# ---------------- 问用户哪些会 ----------------
def offer(store, clock, path_id: str) -> tuple[dict, str] | None:
    """路径确认以后跟一张卡片：点了才测，不理它就是从头学。"""
    path = get_task(store, path_id)
    rows = steps(store, clock, path) if path else []
    if not rows:
        return None
    command = f"/路径 摸底 {path['goal']}"
    body = f"「{path['goal']}」有 {len(rows)} 步还没学过。挑出觉得已经会的，每步考一道解释题，答对了就不用学。"
    return (card("有没有本来就会的？", body, button("先测测哪些已经会了", "primary", kind="suggestion", action="accept", command=command, key="path_probe")),
            f"{body}\n想测就发 `{command}`。")


def ask(store, clock, ref: str, session: str) -> str:
    path = need_path(store, ref)
    rows = _need_steps(store, clock, path)
    store.kv_set(ASK, {"path": path["id"], "session": session, "ts": clock.time(), "shown": 0})
    return ("\n".join([f"「{path['goal']}」里还没学过的步骤：", *(f"{r['no']}. {r['title']}" for r in rows)])
            + "\n\n哪些觉得已经会了？回编号就行，比如“1、3 会”，或者“都测”。每步考一道解释题，答对了就不用学；没挑的照常学。")


def reminder(store, clock, session: str) -> str:
    """清单是命令的回复，不在会话日志里：用户回编号的那句话，要让模型知道编号指的是什么。"""
    st = store.kv_get(ASK)
    if not st:
        return ""
    path = get_task(store, st["path"])
    rows = steps(store, clock, path) if path and path["status"] == "active" else []
    if not rows or st["session"] != session or clock.time() - st["ts"] > ASK_TTL or st["shown"] >= ASK_SHOWS:
        store.kv_set(ASK, None)
        return ""
    store.kv_set(ASK, {**st, "shown": st["shown"] + 1})
    return (f"<path_probe>用户刚点了“先测测哪些已经会了”，看到了学习路径「{path['goal']}」带编号的步骤：{listing(rows)}。"
            f"这句话要是在说哪些会，就调 path_probe（path={path['id']}，steps 照抄他说的编号）；说都不会就不用测，从第一步开始讲；说的是别的事就照常回答，不用提这件事。</path_probe>")


# ---------------- 开始 ----------------
def split(arg: str, store) -> tuple[str, str]:
    """/路径 摸底 <路径> [编号]：路径名自己可能带空格和数字，整段就是一条路径的名字时不拆。"""
    arg = arg.strip()
    if not arg or find_path(store, arg, exact=True):
        return arg, ""
    m = TAIL.match(arg)
    return (m[1].strip(), m[2]) if m else (arg, "")


def guide(goal: str, n: int) -> str:
    """给主 agent 的说明，落进会话日志（不变量 2）。"""
    return (
        f"【摸底 开始】学习路径「{goal}」，共 {n} 题，都是解释题。目的是找出用户本来就会的步骤，不是教他。\n"
        "做法：\n"
        "1. 考哪一步由代码定：第一题在下面，之后每次 quiz_grade 会带上下一题，不用调 quiz_next，也不要照清单自己往下出。"
        "按给出的概念写一道具体的解释题，一次只问一题，不要在题面里给答案或暗示。\n"
        "2. 用户作答后调用 quiz_grade：result 只能是 correct / partial / incorrect / skipped；quote 原样摘抄用户的作答（可以截取一段，不能改写）。"
        "说不会 / 不知道 / 忘了 → incorrect，quote 摘那句话；说跳过 → skipped。判对了这一步就不用学，所以要点没讲到就判 partial，不要放宽。"
        "只有用户说出了一个错误的论断才填 misconception，答得不全不算。\n"
        "3. 判分后只说一句（对了，或者差在哪），不展开讲，学到那一步再讲；同一条回复里接着问下一题。\n"
        "4. 摸底不给提示：用户要提示就告诉他，想不起来说“不会”就行，这一步留着学。没听懂题可以换个说法再问，这不算作答。\n"
        "5. 用户说不测了，调用 quiz_cancel。最后一题判完会给出小结，照着告诉用户。"
    )


def begin(store, clock, ref: str, said: str, *, session_name: str = "", event_index: int = 0, vault_root=None) -> dict:
    """登记这次摸底，说明里带着第一题。event_index = 此刻会话事件数，作答在它之后。"""
    path = need_path(store, ref)
    chosen = pick(said, _need_steps(store, clock, path))
    store.kv_set(ASK, None)
    items = [{"spot_id": r["id"], "title": r["title"], "qtype": "explain", "misconception_id": None, "status": "pending", "hints": 0,
              "asked_at": None, "result": None, "probe": True} for r in chosen]
    store.kv_set(KEY, {"mode": "agent", "topic": path["goal"], "scope": f"「{path['goal']}」摸底", "items": items, "current": None,
                       "session": session_name, "started_at": clock.time(), "explained": [], "probe": path["id"]})
    first = next_item(store, clock, event_index=event_index, session_name=session_name, vault_root=vault_root)
    return {"scope": f"「{path['goal']}」", "n": len(items), "guide": f"{guide(path['goal'], len(items))}\n\n{first}"}
