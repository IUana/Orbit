"""记忆的两边（D40，D79 改）：学习 / 生活 / 通用是每条记忆自己的标签，不再有“当前空间”。

写入：抽取的那次模型调用顺便给每条标上哪一边（不多调模型）；某些工具说的话由代码直接定（TOOL_SPACE）。
召回：每句话由代码判断以哪边为主（lead_of），主次分配名额（quota）——分主次，不隔断：判断错了，另一边最相关的几条也带得到。

为什么不再手动切换：2026-12 的真实数据里 27 次手动切换都是试一下就切回来，按“当时在哪个空间”归类反而记错了大半（D79）。
"""
SPACES = ("study", "life")                 # D78：差旅并进生活
GLOBAL = "global"
DEFAULT_SPACE = "study"
BOTH = "both"                              # 两边差不多：各取一半
LABEL = {"study": "学习", "life": "生活", "global": "通用"}
# 差旅 / travel 是 D78 以前的第三个空间：老习惯、老数据里还会出现，一律当成生活
ALIASES = {"学习": "study", "生活": "life", "差旅": "life", "通用": "global", "全局": "global",
           "study": "study", "life": "life", "travel": "life", "global": "global"}

# 用了这些工具的那一轮，用户说的话属于哪边是确定的，不听模型的
TOOL_SPACE = {**dict.fromkeys(("ledger_add", "ledger_budget", "ledger_summary", "travel_plan", "travel_revise"), "life"),
              **dict.fromkeys(("learn_path", "quiz_start", "quiz_next", "quiz_hint", "quiz_grade", "spot_read"), "study")}

LEAD_MARGIN = 0.05        # 两边最像的那条相似度差不到这么多，就算两边都相关
OTHER_GAP = 0.15          # 次要那边的记忆，最多比主边最像的那条差这么多才带


def normalize(name: str, *, allow_global: bool = False) -> str | None:
    raw = str(name or "").strip()
    space = ALIASES.get(raw.lower()) or ALIASES.get(raw)
    if space == GLOBAL and not allow_global:
        return None
    return space


def label_of(value) -> str:
    """模型给的分类 → 标签。没给或认不出就算通用：通用两边都带得到，标错的代价最小。"""
    return normalize(value, allow_global=True) or GLOBAL


def space_of_tools(names) -> str | None:
    """这一轮用过的工具能定下哪一边；两边的工具都用了就不定，交给抽取时逐条判断。"""
    found = {TOOL_SPACE[n] for n in names if n in TOOL_SPACE}
    return found.pop() if len(found) == 1 else None


def lead_of(best: dict[str, float], floor: float) -> str | None:
    """best = 每边最像的那条记忆的相似度。返回 study / life / both；两边都不够相关就是 None。"""
    study, life = best.get("study", -1.0), best.get("life", -1.0)
    if max(study, life) < floor:
        return None
    if abs(study - life) < LEAD_MARGIN:
        return BOTH
    return "study" if study > life else "life"


def quota(lead: str | None, k: int) -> dict[str, int]:
    """名额。主边和通用合起来最多 3/4（k=8 时是 6 条），另一边最多 1/4；两边都相关时各一半，通用不超过 1/4。"""
    few = max(1, k // 4)
    if lead in SPACES:
        other = "life" if lead == "study" else "study"
        return {"main": k - few, other: few}
    half = max(1, k // 2)
    return {"study": half, "life": half, GLOBAL: few}
