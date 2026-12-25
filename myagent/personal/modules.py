"""功能模块开关（D70 ⑦）：没开的不出现在工具列表、斜杠命令、页面和早报里。

为什么按模块关而不是全开：新用户不一定做科研、不一定记账，开箱就推安全顶会论文、给模型一堆用不上的工具，
既不相关又多占 prompt。所以默认只开官方扩展，别的在首启向导或设置页里自己勾（D83 ⑥）；老用户升级后保持原样（keep_for_old_user）。
记忆、提醒、任务、笔记这些是底座和核心，不能关。
名字存在 PA_MODULES（逗号分隔），有哪些由各扩展的清单给：整个扩展，或者它 [switches] 里能单独关掉的一部分。

值里只写开着的名字。后来才拆出来、以前一直开着的功能（清单里有 unlisted）是例外：关掉时写成 -名字。
这样旧的设置里没提到它，能认出是“写的时候还没有这个开关”，而不是“用户关掉了”，老用户升级后不会少功能。
"""
from .manifest import bundled

LISTING: list[dict] = []        # 设置页和向导里的一行：{name, title, description, official}
for _m in bundled().values():
    if not _m.always:
        LISTING.append({"name": _m.name, "title": _m.title, "description": _m.description, "official": _m.official})
    LISTING += [{"name": k, "title": s.title, "description": s.description, "official": _m.official} for k, s in _m.switches.items()]
LISTING.sort(key=lambda x: not x["official"])
MODULES: dict[str, str] = {x["name"]: x["title"] for x in LISTING}
_UNLISTED = {m.name: m.unlisted for m in bundled().values() if m.unlisted}


def parse(value: str | None) -> set[str]:
    """PA_MODULES → 模块集合。没设置 = 只开官方的；写了不认识的名字就忽略（校验在 settings 里做）。"""
    if value is None or not str(value).strip():
        return parse(DEFAULT)
    names = split(value)
    on = {m for m in names if m in MODULES}
    return on | {m for m, follow in _UNLISTED.items() if f"-{m}" not in names and (follow == "on" or follow in on)}


def shown(value: str | None) -> str:
    """给设置页和模型看的写法：现在开着的全部名字。它们照着改，整份交回来（complete）。"""
    on = parse(value)
    return ",".join(m for m in MODULES if m in on)


def split(value: str) -> list[str]:
    return [m.strip() for m in str(value).replace("，", ",").split(",") if m.strip()]


def complete(value: str) -> str:
    """用户交回来的整份名单 → 存下来的写法：没列出来的就是关掉。有不认识的名字就抛 ValueError。"""
    names = split(value)
    if bad := [m for m in names if m.removeprefix("-") not in MODULES]:
        raise ValueError(f"不认识 {'、'.join(bad)}，只能是 {' / '.join(MODULES)}")
    return dump(names)


def dump(on) -> str:
    """模块集合 → PA_MODULES。一个都没开也要存成非空的值，和“没设置 = 默认”区分开。"""
    on = set(on)
    return ",".join([m for m in MODULES if m in on] + [f"-{m}" for m in _UNLISTED if m not in on]) or ","


DEFAULT = dump(x["name"] for x in LISTING if x["official"])
