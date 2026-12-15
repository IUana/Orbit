"""记忆空间的底层约定（D40）：常量、写入空间和检索过滤的 ContextVar、从会话日志推导当前空间。

为什么用 ContextVar：facts 抽取、episode 生成里有好几处 store.add / retriever.search，层层传参会改动
一串函数签名。后台任务开始时用 space_scope() 设一次，这个任务里的写入就带上对应空间、检索就只看
这个空间加 global；任务之间互不影响（asyncio 每个 task 有自己的 context 副本）。

为什么当前空间从会话日志推导、而不是存 kv：空间切换本来就要写进会话日志（不变量 11），日志是唯一事实来源；
换新会话（/new、04:00 重置）自然回到学习空间，不用另外维护一个状态。
"""
from contextlib import contextmanager
from contextvars import ContextVar

SPACES = ("study", "life", "travel")
GLOBAL = "global"
DEFAULT_SPACE = "study"
LABEL = {"study": "学习", "life": "生活", "travel": "差旅", "global": "全局"}
ALIASES = {"学习": "study", "生活": "life", "差旅": "travel", "全局": "global",
           "study": "study", "life": "life", "travel": "travel", "global": "global"}

WRITE_SPACE: ContextVar[str] = ContextVar("myagent_write_space", default=DEFAULT_SPACE)
READ_SPACES: ContextVar[tuple | None] = ContextVar("myagent_read_spaces", default=None)   # None = 不过滤


def normalize(name: str, *, allow_global: bool = False) -> str | None:
    space = ALIASES.get(str(name or "").strip().lower()) or ALIASES.get(str(name or "").strip())
    if space == GLOBAL and not allow_global:
        return None
    return space


def visible(space: str) -> tuple[str, ...]:
    """某个空间里能看到的记忆：自己的加 global。"""
    return (space, GLOBAL)


@contextmanager
def space_scope(space: str):
    """后台任务里：写入带 space，检索只看 space + global。"""
    w = WRITE_SPACE.set(space)
    r = READ_SPACES.set(visible(space))
    try:
        yield
    finally:
        READ_SPACES.reset(r)
        WRITE_SPACE.reset(w)


def space_at(events: list[dict], idx: int | None = None) -> str:
    """会话日志里第 idx 个事件之前生效的空间：最后一条 space_switch，没有就是学习。"""
    end = len(events) if idx is None else idx
    for e in reversed(events[:end]):
        if e.get("type") == "space_switch":
            return e.get("space") or DEFAULT_SPACE
    return DEFAULT_SPACE
