"""三档自主权（D47）：把原来散在 approval.py 里的策略显式化成“自动 / 确认 / 只读建议”。

- 自动（auto）：直接执行。只读工具；没接触外部内容时写记忆；记账（ledger_add）；生成 / 修改行程预览（travel_plan / travel_revise）。
- 确认（confirm）：发审批卡片。其他写操作、delegate_coding、跨空间检索（R3）；这个 run 读过外部内容
  （tainted）之后写记忆。
- 只读建议（suggest）：不是某个工具的档位，而是 cron / heartbeat / 早晚报这类无人值守 run 的模式——
  只放行只读工具，其余一律拒绝，半夜没人点卡片。skill 执行期的白名单在这之上再收窄一层（skills.py）。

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

from .memory.scope import GLOBAL, normalize

log = logging.getLogger("myagent.autonomy")

AUTO, CONFIRM, DENY = "auto", "confirm", "deny"
RANK = {AUTO: 0, CONFIRM: 1, DENY: 2}
LABEL = {AUTO: "自动", CONFIRM: "确认", DENY: "禁止"}
DECISION = {AUTO: "allow", CONFIRM: "ask", DENY: "deny"}

MEMORY_WRITES = {"core_memory_append", "core_memory_replace"}
# 可撤销的写操作（D47 / D56 / D57）：记账、预算、任务状态（软操作）、空间切换（写进会话日志）、早报反馈；
# 行程只生成预览；提醒只发给用户自己。actions.py 里 auto=True 的操作必须都在这里（测试保证）
AUTO_WRITES = {"ledger_add", "ledger_budget", "travel_plan", "travel_revise", "reminder_add", "task_update", "space_switch",
               "brief_feedback", "review_start", "playbook_preview", "playbook_cancel",
               # D66 / D67：路径只出预览（确认由用户做）；测验状态和掌握度事件都能被下一次测验修正
               "learn_path", "quiz_start", "quiz_next", "quiz_hint", "quiz_grade", "quiz_cancel",
               # D73：决定和目标都只出预览卡（记不记、开不开始由用户点）；暂停 / 恢复 / 关闭目标只改状态
               "decision_propose", "goal_propose", "goal_update"}
CODER_AUTO = {"write_file", "edit_file"}         # coding sub-agent 工作区内读写文件（路径护栏兜底）
CROSS_SPACE_TOOLS = {"memory_search"}            # 带 space= 参数时可能跨空间（D40）
MODES = ("main", "coder", "suggest")
STANDARD, ASK_ALL, READONLY = "standard", "ask", "readonly"
PERMISSION_MODES = {STANDARD: "标准", ASK_ALL: "每步都问", READONLY: "只读"}
PERMISSION_KV = "permission_mode"


def parse_permission(text: str) -> str | None:
    t = str(text or "").strip().lower()
    for mode, label in PERMISSION_MODES.items():
        if t in (mode, label):
            return mode
    return {"默认": STANDARD, "都问": ASK_ALL, "每次都问": ASK_ALL, "全部确认": ASK_ALL}.get(t)


def is_cross_space(tool, args, current_space) -> bool:
    """显式指定了别的空间（或 all）就是跨空间。global 和当前空间本来就可见，不算。"""
    if tool.name not in CROSS_SPACE_TOOLS or not args:
        return False
    raw = str(args.get("space") or "").strip()
    if not raw:
        return False
    if raw.lower() == "all":
        return True
    target = normalize(raw, allow_global=True)
    return target not in (GLOBAL, current_space)


def builtin_level(tool, agent, mode: str, args=None, current_space=None) -> tuple[str, str]:
    """内置档位和理由。理由会出现在拒绝信息和 /autonomy 里，所以写给人看。"""
    if is_cross_space(tool, args, current_space):
        if mode == "suggest":
            return DENY, "只读建议档：定时任务不能跨空间检索"
        return CONFIRM, "跨空间检索记忆（空间隔离，不变量 11）"
    if mode == "suggest":
        return (AUTO, "只读工具") if tool.read_only else (DENY, "只读建议档：定时任务和心跳只能使用只读工具")
    if tool.read_only:
        return AUTO, "只读工具"
    if mode == "coder":
        return (AUTO, "工作区内读写文件") if tool.name in CODER_AUTO else (CONFIRM, "coding sub-agent 的其他操作")
    if tool.name in MEMORY_WRITES:
        tainted = bool(agent is not None and agent.run_state.get("tainted"))
        return (CONFIRM, "这个 run 读过外部内容，写记忆要确认") if tainted else (AUTO, "写记忆（未接触外部内容）")
    if tool.name in AUTO_WRITES:
        return AUTO, "可撤销的写操作（记账 / 提醒 / 行程预览）"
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
        self.space_getter = None            # Gateway 挂上：判断 memory_search 的 space= 是不是跨空间
        self.mode_getter = None             # Gateway 挂上：全局权限模式（D71 ⑧），返回 PERMISSION_MODES 的键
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

    def level(self, tool, agent, mode: str, args=None) -> tuple[str, str]:
        """取内置档位和覆盖档位里更严的一个：覆盖只能收紧。"""
        current = self.space_getter() if self.space_getter else None
        base, reason = builtin_level(tool, agent, mode, args, current)
        override = self.overrides.get(tool.name)
        if override and RANK[override] > RANK[base]:
            base, reason = override, f"autonomy.toml 把 {tool.name} 调到了「{LABEL[override]}」"
        perm = self.permission()
        if mode != "suggest" and not tool.read_only and perm != STANDARD:
            if perm == READONLY and base != DENY:
                return DENY, "现在是只读模式：写操作一律不执行（在输入框的“+”菜单或 /autonomy mode 里切回标准）"
            if perm == ASK_ALL and base == AUTO:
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
            groups[lvl].append(name + ("*" if name in self.overrides and RANK[self.overrides[name]] > RANK[builtin_level(tool, None, 'main')[0]] else ""))
            if name in MEMORY_WRITES and lvl == AUTO:
                tainted_flip.append(name)
        lines = [f"权限模式：{PERMISSION_MODES[self.permission()]}（/autonomy mode 标准|每步都问|只读）", "自主权（主会话）："]
        for lvl in (AUTO, CONFIRM, DENY):
            if groups[lvl]:
                lines.append(f"- {LABEL[lvl]}：{', '.join(groups[lvl])}")
        if tainted_flip:
            lines.append(f"  其中 {', '.join(tainted_flip)} 在这个 run 读过外部内容之后改为「确认」。")
        lines.append("- 只读建议：cron、heartbeat、早晚报的 run 只能用只读工具（内置，不能放开）；"
                     "skill 执行期间再按白名单收窄。")
        lines.append("- 跨空间检索（memory_search 带 space=别的空间 / all）一律要确认；定时任务里禁止。")
        lines.append("coding sub-agent：工作区内读写文件自动，shell 等其他操作要确认，可授权到任务结束。")
        loosen = [n for n, lv in self.overrides.items() if n in tools
                  and RANK[lv] < RANK[builtin_level(tools[n], None, "main")[0]]]
        notes = [f"{n} = {self.overrides[n]}（只能调严，不能调松，已忽略）" for n in loosen] + self.ignored
        where = f"配置文件：{self.path}" if self.path else "没有配置文件"
        lines.append(f"{where}（* 表示被配置调严；改完发 /autonomy reload）")
        if notes:
            lines.append("未生效的配置：" + "；".join(notes))
        return "\n".join(lines)
