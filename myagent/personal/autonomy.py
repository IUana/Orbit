"""三档自主权（D47）：把原来散在 approval.py 里的策略显式化成“自动 / 确认 / 只读建议”。

- 自动（auto）：直接执行。只读工具；上下文里没有外部内容时写记忆；扩展登记的可撤销操作（记账、提醒、只出预览的，D83）。
- 确认（confirm）：发审批卡片。其他写操作、delegate_coding；这段对话里还留着外部内容时写记忆
  （D90：以前只看这一轮，下一轮网页原文还在上下文里，写记忆却变回自动了）。
- 只读建议（suggest）：不是某个工具的档位，而是 cron / heartbeat / 早晚报这类无人值守 run 的模式——
  只放行只读工具，其余一律拒绝，半夜没人点卡片。skill 执行期的白名单在这之上再收窄一层（扩展的 guard 事件）。

PA_HOME/autonomy.toml 可以对单个工具调高档位，但只能更严，不能更松：
    [tools]
    write_note = "deny"          # 主会话里也不许写笔记
    memory_search = "confirm"    # 查记忆也要我点一下
往松了调（比如把 delegate_coding 设成 auto）会被忽略并在 /autonomy 里提示。内置的只读建议档无论怎么配都不会放开写操作。

全局权限模式（D71 ⑧，桌面端“+”菜单和 /autonomy mode 切换，存 kv）：标准 = 上面的档位；每步都问 = 自动档的
写操作也发审批；只读 = 写操作一律拒绝。和 autonomy.toml 一样只能更严，没有“全部自动”——放松档位会扩大注入的影响面。
"""
import logging
import tomllib
from pathlib import Path

log = logging.getLogger("myagent.autonomy")

AUTO, CONFIRM, DENY = "auto", "confirm", "deny"
RANK = {AUTO: 0, CONFIRM: 1, DENY: 2}
LABEL = {AUTO: "自动", CONFIRM: "确认", DENY: "禁止"}
DECISION = {AUTO: "allow", CONFIRM: "ask", DENY: "deny"}

MEMORY_WRITES = {"core_memory_append", "core_memory_replace", "rule_add", "rule_update", "focus_set"}
# 可撤销的写操作（D47 / D57）。actions.py 里 auto=True 的操作必须都在这里（测试保证）；扩展的由自带扩展自己登记（ext.py）
AUTO_WRITES = {# D73：决定和目标都只出预览卡（记不记、开不开始由用户点）；暂停 / 恢复 / 关闭目标只改状态
               "decision_propose", "goal_propose", "goal_update",
               "memory_fix",         # 只出改正的卡片，用户点了才改（D101）
               "task_resume"}        # 接着做重启前那件事：里面的每一步照样各自审批
CODER_AUTO = {"write_file", "edit_file"}         # coding sub-agent 工作区内读写文件（路径护栏兜底）
MODES = ("main", "coder", "sandbox", "suggest")
STANDARD, ASK_ALL, READONLY = "standard", "ask", "readonly"
PERMISSION_MODES = {STANDARD: "标准", ASK_ALL: "每步都问", READONLY: "只读"}
PERMISSION_KV = "permission_mode"


def parse_permission(text: str) -> str | None:
    t = str(text or "").strip().lower()
    for mode, label in PERMISSION_MODES.items():
        if t in (mode, label):
            return mode
    return {"默认": STANDARD, "都问": ASK_ALL, "每次都问": ASK_ALL, "全部确认": ASK_ALL}.get(t)


def set_permission(store, text: str) -> str:
    """全局权限模式（D71 ⑧）：只能由用户切换（桌面端“+”菜单、/autonomy mode），没有对应的模型工具，
    这样被注入的内容也没法把只读模式改回去。"""
    mode = parse_permission(text)
    if mode is None:
        raise ValueError("权限模式只有：标准 / 每步都问 / 只读")
    store.kv_set(PERMISSION_KV, mode)
    tail = {STANDARD: "只读工具和可撤销的写操作自动执行，其他写操作要你确认。",
            ASK_ALL: "所有写操作（记账、设提醒、改设置也算）都要你确认。",
            READONLY: "所有写操作一律不执行，只读查询照常。"}[mode]
    return f"权限模式已切换为「{PERMISSION_MODES[mode]}」：{tail}"


def builtin_level(tool, agent, mode: str, args=None, ext_auto=frozenset()) -> tuple[str, str]:
    """内置档位和理由。理由会出现在拒绝信息和 /autonomy 里，所以写给人看。"""
    if mode == "suggest":
        return (AUTO, "只读工具") if tool.read_only else (DENY, "只读建议档：定时任务和心跳只能使用只读工具")
    if tool.read_only:
        return AUTO, "只读工具"
    if mode == "sandbox":
        return AUTO, "在沙箱里的副本上操作，碰不到外面（D98）"
    if mode == "coder":
        return (AUTO, "工作区内读写文件") if tool.name in CODER_AUTO else (CONFIRM, "coding sub-agent 的其他操作")
    if tool.name in MEMORY_WRITES:
        held = agent is not None and (agent.run_state.get("tainted") or agent.session.holds_external())
        return (CONFIRM, "这段对话里还有外部内容，写记忆要确认") if held else (AUTO, "写记忆（上下文里没有外部内容）")
    if tool.name in AUTO_WRITES or tool.name in ext_auto:
        return AUTO, "可撤销的写操作（记账 / 提醒 / 只出预览的操作）"
    if tool.name == "config_set":
        from .config_actions import is_auto_key      # 延迟导入：config_actions → settings 链较长，避免循环
        key = (args or {}).get("key")
        if key and is_auto_key(key):          # 没有参数（/autonomy 列表）按更严的“确认”显示
            return AUTO, "不用重启的设置（回复后可一键撤销）"
        return CONFIRM, "要重启才生效的设置"
    return CONFIRM, "写操作"


class Autonomy:
    def __init__(self, overrides: dict | None = None, *, path: Path | None = None):
        self.path = Path(path) if path else None
        self.mode_getter = None             # Gateway 挂上：全局权限模式（D71 ⑧），返回 PERMISSION_MODES 的键
        self.ext_auto = frozenset()         # Gateway 挂上：自带扩展登记的可撤销写操作（D83）
        self.overrides: dict[str, str] = {}
        self.ignored: list[str] = []        # 配错或往松了调的项，/autonomy 里提示
        for name, level in (overrides or {}).items():
            level = str(level).strip().lower()
            if level not in RANK:
                self.ignored.append(f"{name} = {level!r}（只能是 auto / confirm / deny）")
                continue
            self.overrides[str(name)] = level

    @classmethod
    def load(cls, path: Path) -> "Autonomy":
        path = Path(path)
        if not path.is_file():
            return cls(path=path)
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            # 配置坏了不能让整个助手起不来；按内置档位跑，并在 /autonomy 里说清楚
            log.warning("autonomy.toml 解析失败，按内置档位运行：%s", e)
            inst = cls(path=path)
            inst.ignored.append(f"文件解析失败：{e}")
            return inst
        tools = data.get("tools", {})
        return cls(tools if isinstance(tools, dict) else {}, path=path)

    def builtin(self, tool, agent, mode: str, args=None) -> tuple[str, str]:
        return builtin_level(tool, agent, mode, args, self.ext_auto)

    def level(self, tool, agent, mode: str, args=None) -> tuple[str, str]:
        """取内置档位和覆盖档位里更严的一个：覆盖只能收紧。"""
        base, reason = self.builtin(tool, agent, mode, args)
        override = self.overrides.get(tool.name)
        if override and RANK[override] > RANK[base]:
            base, reason = override, f"autonomy.toml 把 {tool.name} 调到了「{LABEL[override]}」"
        perm = self.permission()
        if mode != "suggest" and not tool.read_only and perm != STANDARD:
            if perm == READONLY and base != DENY:
                return DENY, "现在是只读模式：写操作一律不执行（在输入框的“+”菜单或 /autonomy mode 里切回标准）"
            if perm == ASK_ALL and base == AUTO and mode != "sandbox":     # 沙箱里只动副本；开工和合回来那两步照样问
                return CONFIRM, "现在是“每步都问”模式"
        return base, reason

    def permission(self) -> str:
        mode = self.mode_getter() if self.mode_getter else STANDARD
        return mode if mode in PERMISSION_MODES else STANDARD

    def policy(self, mode: str):
        """给 Approvals.hook 用的策略函数：返回 (allow | ask | deny, 理由)。"""
        if mode not in MODES:
            raise ValueError(f"未知的自主权模式 {mode}")

        def decide(tool, args, agent):
            lvl, reason = self.level(tool, agent, mode, args)
            return DECISION[lvl], reason
        return decide

    def describe(self, tools: dict) -> str:
        """/autonomy：列出每个工具在主会话里的档位。"""
        groups: dict[str, list[str]] = {AUTO: [], CONFIRM: [], DENY: []}
        tainted_flip = []
        for name in sorted(tools):
            tool = tools[name]
            lvl, _ = self.level(tool, None, "main")
            groups[lvl].append(name + ("*" if name in self.overrides and RANK[self.overrides[name]] > RANK[self.builtin(tool, None, 'main')[0]] else ""))
            if name in MEMORY_WRITES and lvl == AUTO:
                tainted_flip.append(name)
        lines = [f"权限模式：{PERMISSION_MODES[self.permission()]}（/autonomy mode 标准|每步都问|只读）", "自主权（主会话）："]
        for lvl in (AUTO, CONFIRM, DENY):
            if groups[lvl]:
                lines.append(f"- {LABEL[lvl]}：{', '.join(groups[lvl])}")
        if tainted_flip:
            lines.append(f"  其中 {', '.join(tainted_flip)} 在这段对话读过外部内容之后改为「确认」，换到新的一段就恢复。")
        lines.append("- 只读建议：cron、heartbeat、早晚报的 run 只能用只读工具（内置，不能放开）；"
                     "skill 执行期间再按白名单收窄。")
        lines.append("coding sub-agent：在沙箱里的副本上做，里面不问；开工、连没放行的网站、合回原项目要你点头。"
                     "你点名直接在电脑上跑的，工作区内读写文件自动，shell 等其他操作要确认，可授权到任务结束。")
        loosen = [n for n, lv in self.overrides.items() if n in tools
                  and RANK[lv] < RANK[self.builtin(tools[n], None, "main")[0]]]
        notes = [f"{n} = {self.overrides[n]}（只能调严，不能调松，已忽略）" for n in loosen] + self.ignored
        where = f"配置文件：{self.path}" if self.path else "没有配置文件"
        lines.append(f"{where}（* 表示被配置调严；改完发 /autonomy reload）")
        if notes:
            lines.append("未生效的配置：" + "；".join(notes))
        return "\n".join(lines)
