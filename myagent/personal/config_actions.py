"""对话里改设置（D70 ⑥ / D71 ⑨）：“早报改到 8 点”“不用给我发简报了”由 agent 调工具改。

只开放 settings.CHAT_SETTABLE 里的几项；密钥、路径、开发者选项只能在设置页改（理由见 settings.py）。
不用重启的改动（早晚报开关和时间、顺带建议、常住城市、配色）直接执行，网关在回复后跟一张“撤销”卡片；
要重启才生效的（功能模块）仍要审批——档位在 autonomy.builtin_level 里按 is_auto_key 判定。
写入走 Settings.update（整体校验、写 PA_HOME/.env），能立即生效的由网关的 apply_settings 同步。
"""
from .actions import Action
from .modules import MODULES
from .settings import BY_KEY, CHAT_SETTABLE, LIVE, ON_OFF, SettingsError
from ..tools import ToolError, params

# 顺序有讲究：“早报时间”要先于“早报”匹配
ALIASES = {"早报时间": "PA_MORNING_BRIEF_AT", "晚间时间": "PA_EVENING_CHECKIN_AT", "晚报时间": "PA_EVENING_CHECKIN_AT",
           "早报": "PA_MORNING_BRIEF", "简报": "PA_MORNING_BRIEF", "晚间": "PA_EVENING_CHECKIN", "晚报": "PA_EVENING_CHECKIN",
           "建议": "PA_SUGGESTIONS", "介绍新功能": "PA_SUGGESTIONS",
           "城市": "PA_HOME_CITY", "常住": "PA_HOME_CITY", "模块": "PA_MODULES", "功能": "PA_MODULES",
           "配色": "PA_THEME", "主题": "PA_THEME"}
_ON = {"on", "开", "打开", "开启", "启用", "要", "true", "1", "yes"}
_OFF = {"off", "关", "关闭", "关掉", "停", "停用", "不要", "不用", "false", "0", "no"}


def resolve_key(key: str) -> str:
    k = str(key or "").strip()
    if k in CHAT_SETTABLE:
        return k
    for word, target in ALIASES.items():
        if word in k:
            return target
    if k in BY_KEY:
        raise ToolError(f"「{BY_KEY[k].label}」不能在对话里改（密钥、路径和开发者选项只能在设置页改），请用户打开设置页。")
    raise ToolError("能在对话里改的只有：" + "、".join(BY_KEY[x].label for x in CHAT_SETTABLE))


def normalize_value(key: str, value) -> str:
    """开关类字段接受“关 / 不要 / off”这类说法，统一成 on / off。"""
    v = str(value or "").strip()
    if BY_KEY[key].choices == ON_OFF and v:
        low = v.lower()
        if low in _ON:
            return "on"
        if low in _OFF:
            return "off"
    return v


def shown_value(key: str, value: str | None) -> str:
    """给人看的值：开关显示成 开 / 关，空值显示默认值。"""
    v = value or BY_KEY[key].default or ""
    if BY_KEY[key].choices == ON_OFF:
        return "关" if v == "off" else "开"
    return v or "（未设置）"


def is_auto_key(key) -> bool:
    """不用重启、能一键撤销的设置直接执行（D71 ⑨）。白名单外的键也放行：工具在写入前就报错，
    模型拿到“去设置页改”的说明，比弹一张注定要拒的审批卡片有用。"""
    try:
        return not BY_KEY[resolve_key(str(key or ""))].restart
    except ToolError:
        return True


def make_config_actions(settings, apply, on_change=None):
    """apply(changed_keys) -> list[str]：网关把能立即生效的设置同步到运行中的状态，返回已生效的键。
    on_change(key, old, new)：直接执行的改动交给网关，回复之后发“撤销”卡片。"""

    def current(key: str) -> str:
        return settings.environ.get(key) or BY_KEY[key].default or ""

    def shown(key: str, value: str | None = None) -> str:
        return shown_value(key, current(key) if value is None else value)

    def config_show() -> str:
        lines = [f"- {BY_KEY[k].label}：{shown(k)}" for k in CHAT_SETTABLE]
        mods = "、".join(f"{k}={v.split('（')[0]}" for k, v in MODULES.items())
        return ("可以在对话里改的设置：\n" + "\n".join(lines) + f"\n（模块名：{mods}；密钥、路径等请在设置页改）")

    def config_set(key: str, value: str) -> str:
        k = resolve_key(key)
        new = normalize_value(k, value)
        old = current(k)
        try:
            res = settings.update({k: new})
        except SettingsError as e:
            raise ToolError(str(e)) from None
        if not res["changed"]:
            return f"{BY_KEY[k].label}本来就是 {shown(k)}，没有改动。"
        if res["overridden"]:
            return f"已写进设置文件，但{BY_KEY[k].label}被环境变量覆盖了，实际不会变：请用户检查启动环境。"
        live = apply(res["changed"])
        how = "已经生效" if k in live else ("重启网关后生效" if BY_KEY[k].restart else "下次启动 pa 时生效")
        if on_change is not None and not BY_KEY[k].restart:
            on_change(k, old, current(k))
        return f"已把{BY_KEY[k].label}改成 {shown(k)}，{how}。"

    def describe(args: dict) -> str:
        k = resolve_key(str(args.get("key", "")))
        f = BY_KEY[k]
        when = "立即生效" if k in LIVE else ("重启网关后生效" if f.restart else "下次启动 pa 时生效")
        new = normalize_value(k, args.get("value", ""))
        return f"把{f.label}从 {shown(k)} 改成 {shown(k, new) if new else '默认值'}（{when}）"

    names = "、".join(f"{k}（{BY_KEY[k].label}）" for k in CHAT_SETTABLE)
    return [
        Action("config_show", "查看能在对话里改的设置及当前值。", config_show, params([]), read_only=True),
        Action("config_set", f"用户要求改设置时用（比如“早报改到 8 点”“不用给我发简报了”“别再建议我复盘”）。key 只能是 {names}；"
               f"value 是新值：开关写 on / off，时间写 HH:MM，模块写逗号分隔的模块名（{', '.join(MODULES)}），清空 = 恢复默认。"
               "不用重启的改动直接生效、用户能一键撤销；改模块要用户审批。密钥、路径、开发者选项不能在对话里改，告诉用户去设置页。",
               config_set, params(["key", "value"], key="string", value="string"), describe=describe),
    ], {}
