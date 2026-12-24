"""TUI 的配色与消息块（D59）：仿 Pi 的主题，把“谁说的”用版式区分开。

为什么：12-08 实机使用时，用户消息只剩输入时那一行“学习 › …”，Agent 的 Markdown 回复紧跟在后面，
两者分不清。Pi 的做法是给用户消息整行宽的背景色块，助手正文不加背景，工具调用画成按状态换色的块
（主题里的 userMessageBg / toolPendingBg / toolSuccessBg / toolErrorBg）。这里照这个思路做：

- 用户消息：整行宽、带背景色的块，左右留白；
- 助手正文：无背景的 Markdown，左边缩进一格；
- 工具调用：带背景的块，运行中 / 成功 / 失败三种底色，显示工具名、参数摘要和截断后的结果；
- 主动消息：单独边框色的面板，标题写来源。

颜色集中在 THEMES 一张表里，PA_THEME=dark|light 选择（默认 dark）。终端不支持真彩色时 rich 会自动降到 256 色。
渲染函数都是纯函数，测试里用录制模式的 Console 就能检查底色，不需要真终端。
"""
import json
import os

from rich.console import Group
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.text import Text

# 颜色一律写 #RRGGBB：rich 和 prompt_toolkit（状态栏、边框）都认，颜色名两边不通用（grey58 之类 prompt_toolkit 不认）
THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "user_bg": "#343a46", "user_fg": "#e6e6e6", "accent": "#8abeb7",
        "tool_pending_bg": "#1f2433", "tool_success_bg": "#1d2a22", "tool_error_bg": "#3a1f22",
        "tool_title": "#c5c8c6", "muted": "#949494", "thinking": "#808080",
        "proactive_border": "#56b6c2", "late_border": "#5f87d7", "approval_border": "#e5c07b",
        "warning": "#e5c07b", "error": "#e06c75",
    },
    "light": {
        "user_bg": "#e4e7ee", "user_fg": "#1f2328", "accent": "#2f6f6a",
        "tool_pending_bg": "#e8ebf7", "tool_success_bg": "#e3f2e7", "tool_error_bg": "#fbe4e4",
        "tool_title": "#30363d", "muted": "#6c6c6c", "thinking": "#808080",
        "proactive_border": "#008787", "late_border": "#1f5fbf", "approval_border": "#c36a00",
        "warning": "#c36a00", "error": "#c62828",
    },
}

TOOL_RESULT_LINES = 4      # 工具结果最多显示几行（完整结果在会话日志里，/trace replay 能看）
TOOL_ARGS_CHARS = 120


def load_theme(name: str | None = None) -> dict[str, str]:
    name = (name or os.environ.get("PA_THEME") or "dark").strip().lower()
    return dict(THEMES.get(name, THEMES["dark"]))


def user_block(text: str, theme: dict) -> Padding:
    """用户消息：整行宽的背景色块（expand），上下各留一行空白。"""
    return Padding(Text(text, style=theme["user_fg"]), (1, 2), style=f"on {theme['user_bg']}", expand=True)


def assistant_block(markdown: str) -> Padding:
    return Padding(Markdown(markdown), (0, 1))


def _args_preview(args) -> str:
    text = json.dumps(args or {}, ensure_ascii=False)
    return text if len(text) <= TOOL_ARGS_CHARS else text[:TOOL_ARGS_CHARS] + "…"


def progress_line(text: str, percent, theme: dict, width: int = 24) -> Text:
    """实时进度：有百分比画进度条，没有（服务器没给总大小、只知道下了多少）就只写文字。"""
    if percent is None:
        return Text(f"  ↓ {text}", style=theme["muted"])
    percent = max(0, min(100, int(percent)))
    done = percent * width // 100
    return Text.assemble(("  " + "█" * done, theme["accent"]), ("░" * (width - done), theme["muted"]),
                         (f" {percent:>3}%", "bold"), (f"  {text}", theme["muted"]))


def tool_block(name: str, args, theme: dict, *, state: str = "pending", result: str = "", progress=None) -> Padding:
    """state: pending（运行中，只在 Live 区里出现）/ success / error（定稿进滚动历史）。"""
    bg = theme[{"pending": "tool_pending_bg", "success": "tool_success_bg", "error": "tool_error_bg"}[state]]
    head = Text.assemble(("→ ", theme["muted"]), (name, f"bold {theme['tool_title']}"), " ",
                         (_args_preview(args), theme["muted"]))
    parts = [head]
    if state == "pending":
        parts.append(progress_line(*progress, theme) if progress else Text("  运行中…", style=theme["muted"]))
    else:
        lines = [ln for ln in str(result or "").strip().splitlines() if ln.strip()] or ["（无输出）"]
        mark, style = ("✗", theme["error"]) if state == "error" else ("✓", theme["muted"])
        shown = lines[:TOOL_RESULT_LINES]
        for i, ln in enumerate(shown):
            parts.append(Text(f"  {mark if i == 0 else ' '} {ln[:160]}", style=style))
        if len(lines) > len(shown):
            parts.append(Text(f"    …还有 {len(lines) - len(shown)} 行", style=theme["muted"]))
    return Padding(Group(*parts), (0, 1), style=f"on {bg}", expand=True)


def proactive_panel(text: str, title: str, theme: dict) -> Panel:
    return Panel(Markdown(text), title=title, title_align="left", border_style=theme["proactive_border"])


def late_panel(body, theme: dict) -> Panel:
    return Panel(body, title="之前那条的结果", title_align="left", border_style=theme["late_border"])


def approval_panel(summary: str, theme: dict) -> Panel:
    return Panel(summary, title="需要审批", title_align="left", border_style=theme["approval_border"])


def choice_panel(text: str, options: list[str], selected: int, theme: dict) -> Panel:
    """任务还在跑时又发了一条（D82）：列出两种处理方式，选中的那行高亮。"""
    preview = text if len(text) <= 200 else text[:200] + "…"
    rows = [Text(f"{'›' if i == selected else ' '} [{i + 1}] {o}", style=f"bold {theme['accent']}" if i == selected else "")
            for i, o in enumerate(options)]
    return Panel(Group(Text(preview, style=theme["muted"]), Text(""), *rows), title="任务还在运行，这条消息怎么处理？",
                 title_align="left", border_style=theme["approval_border"])


def card_panel(title: str, body: str, buttons: list[str], theme: dict) -> Panel:
    """确认卡片（D64）：贴在对话流里；按键提示在状态栏。"""
    parts = [Markdown(body or "（空）")]
    if buttons:
        parts += [Text(""), Text("   ".join(f"[{i + 1}] {b}" for i, b in enumerate(buttons)), style=f"bold {theme['accent']}")]
    return Panel(Group(*parts), title=title or "确认卡片", title_align="left", border_style=theme["approval_border"])


__all__ = ["THEMES", "load_theme", "user_block", "assistant_block", "tool_block", "proactive_panel",
           "late_panel", "approval_panel", "choice_panel", "card_panel"]
