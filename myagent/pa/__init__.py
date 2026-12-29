"""orbit：Orbit 命令行（D55 原名 pa，D72 改名）。连到常驻网关的客户端，仿 Pi Agent CLI 的交互。
包名仍是 myagent.pa（python -m myagent.pa 照常可用），只有安装后的命令叫 orbit。

    orbit                     进入 TUI（多行编辑、斜杠命令补全、状态栏、Markdown 渲染）
    orbit ask "问题"           跑一轮对话，打印回复
    orbit cmd "/任意斜杠命令"   透传一条斜杠命令
    orbit brief | checkin | ledger 35 午饭 | trip 12-20 去上海 3 天 | search 词 | task | inspect
    orbit start | stop | status  管理后台网关
    orbit autostart on|off     登录时自动启动网关（Windows 计划任务）
    orbit gateway [--foreground] 直接运行网关（orbit start 在后台调用的就是它）

所有操作都经网关执行：网关是唯一负责调度和写库的进程，网关不在线时 orbit 只报错、不自动拉起。
"""
import argparse
import asyncio
import os
import sys
from pathlib import Path

from ..personal.manifest import bundled

# 短命令 → 网关里的斜杠命令（D55 ⑥）：底座的几条 + 自带扩展清单里 [cli] 的。没开的扩展由网关回答怎么开。其余命令用 orbit cmd 透传
ALIASES = {"brief": "/brief", "checkin": "/checkin", "search": "/memory search", "inspect": "/inspect",
           **{word: cmd for m in bundled().values() for word, cmd in m.cli.items()}}


def _home() -> Path:
    return Path(os.environ.get("PA_HOME", "~/.myagent-personal")).expanduser()


def _load_env():
    # 仓库 .env（从当前目录往上找，开发用）优先，其次 PA_HOME/.env（向导和设置页写的，D70）
    from ..personal.settings import load_env
    load_env()


def _print_markdown(text: str):
    if sys.stdout.isatty():
        try:
            from rich.console import Console
            from rich.markdown import Markdown
            Console().print(Markdown(text))
            return
        except ImportError:
            pass
    print(text)


def _tty_approve(msg: dict) -> str:
    """orbit ask 在终端里跑时可以当场审批；被脚本调用（非 tty）时一律拒绝。"""
    if not sys.stdin.isatty():
        return "deny"
    say = {"once": "允许一次", "task": "本任务内总是允许", "deny": "拒绝", **(msg.get("labels") or {})}
    grant = f" / [t] {say['task']}" if msg.get("allow_task_grant") else ""
    ans = input(f"\n  ? {msg.get('summary')}\n  [y] {say['once']}{grant} / [n] {say['deny']}: ").strip().lower()
    return {"y": "once", "t": "task"}.get(ans, "deny")


def run_text(text: str, *, stream: bool) -> int:
    from .client import GatewayOffline, GatewayRejected, run_once
    streamed = {"any": False}

    def on_event(msg):
        t = msg.get("type")
        if not stream:
            return
        if t == "delta" and msg.get("kind") == "text":
            streamed["any"] = True
            print(msg.get("text", ""), end="", flush=True)
        elif t == "tool_start":
            print(f"\n  → {msg.get('name')}", file=sys.stderr)
        elif t == "interim":
            print(msg.get("text", ""))

    try:
        reply, _ = asyncio.run(run_once(_home(), text, on_event=on_event, approve=_tty_approve))
    except (GatewayOffline, GatewayRejected) as e:
        print(str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断（网关里的任务可以用 orbit cmd /stop 停止）。", file=sys.stderr)
        return 130
    if streamed["any"]:
        print()
    else:
        _print_markdown(reply)
    return 0


def main(argv=None):
    if os.name == "nt" and sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    _load_env()
    ap = argparse.ArgumentParser(prog="orbit", description="Orbit 命令行（连到常驻网关）")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("ask", help="跑一轮对话")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("cmd", help="透传一条斜杠命令，如 orbit cmd \"/memory export json\"")
    p.add_argument("text", nargs="+")
    for name, target in ALIASES.items():
        p = sub.add_parser(name, help=f"= {target}")
        p.add_argument("args", nargs="*")
    sub.add_parser("start", help="后台启动网关")
    sub.add_parser("stop", help="停止网关")
    sub.add_parser("status", help="网关状态")
    p = sub.add_parser("autostart", help="登录时自动启动网关")
    p.add_argument("state", choices=["on", "off", "status"])
    p = sub.add_parser("gateway", help="直接运行网关")
    p.add_argument("--foreground", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd is None:
        from .tui import run_tui
        return run_tui(_home())
    if args.cmd == "ask":
        return run_text(" ".join(args.text), stream=sys.stdout.isatty())
    if args.cmd == "cmd":
        text = " ".join(args.text)
        return run_text(text if text.startswith("/") else "/" + text, stream=False)
    if args.cmd in ALIASES:
        return run_text(" ".join([ALIASES[args.cmd], *args.args]).strip(), stream=False)

    from . import daemon
    home = _home()
    if args.cmd == "start":
        print(daemon.start(home))
    elif args.cmd == "stop":
        print(daemon.stop(home))
    elif args.cmd == "status":
        print(daemon.status(home))
    elif args.cmd == "autostart":
        print(daemon.autostart_state() if args.state == "status" else daemon.autostart(args.state == "on"))
    elif args.cmd == "gateway":
        from ..cli import main as cli_main
        cli_main(["gateway", *(["--foreground"] if args.foreground else [])])
    return 0
