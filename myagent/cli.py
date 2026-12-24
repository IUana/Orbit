"""交互层。

    python -m myagent                 coding agent（和原手册一样的 REPL，只是循环变成了 async）
    python -m myagent -p "任务"        coding agent headless 模式
    python -m myagent gateway         Personal Agent 常驻网关（无窗口后台跑；orbit start 就是这样拉起它的）
    python -m myagent gateway --foreground   前台跑网关，日志打到终端，调试用（= orbit gateway --foreground）
    python -m myagent personal        旧入口，等同 gateway --foreground

和网关交互用 pa（myagent/pa）：pa 是连到常驻网关的客户端（D55）。
"""
import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from .agent import Agent
from .llm import OpenAICompatLLM
from .prompt import build_system_prompt, load_skills
from .session import Session
from .tools import make_tools


def make_approval(mode: str):
    """mode: ask（逐个确认）| deny（非交互，拒绝所有写操作）| yolo（全部放行）"""
    always: set[str] = set()

    def before_tool(tool, args):
        if tool.read_only or mode == "yolo" or tool.name in always:
            return None
        if mode == "deny":
            return "非交互模式禁止有副作用的工具，需要时加 --yolo"
        print(f"\n  ? {tool.name} {json.dumps(args, ensure_ascii=False)[:300]}")
        answer = input("  允许执行? [y]是 / [a]本会话总是允许 / [n]拒绝: ").strip().lower()
        if answer == "a":
            always.add(tool.name)
        return None if answer in ("y", "a") else "用户拒绝了这次调用"
    return before_tool


def render(type_, data):
    if type_ == "delta":
        style = "\033[2m" if data["kind"] == "thinking" else ""
        print(f"{style}{data['text']}\033[0m", end="", flush=True)
    elif type_ == "tool_start":
        print(f"\n  → {data['name']} {json.dumps(data['args'], ensure_ascii=False)[:120]}")
    elif type_ == "tool_end":
        first = (data["result"].strip().splitlines() or [""])[0][:100]
        print(f"    {'✗' if data['is_error'] else '✓'} {first}")
    elif type_ == "compaction":
        print(f"\n  [上下文约 {data['tokens_before']} tokens，正在压缩…]")


def run_coding(args):
    cwd = Path.cwd()
    session_path = Path(args.resume) if args.resume else \
        cwd / ".myagent" / "sessions" / f"{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    agent = Agent(OpenAICompatLLM(), make_tools(cwd), Session(session_path),
                  build_system_prompt(cwd, load_skills(cwd)))
    agent.on("before_tool", make_approval("yolo" if args.yolo else "deny" if args.prompt else "ask"))
    # asyncio.Runner 让多次 run 共用一个事件循环（AsyncOpenAI 的连接池绑定在循环上）。
    # Ctrl+C 时 Runner 会取消正在跑的任务：agent 补齐 tool 结果后抛出，这里接住 KeyboardInterrupt 回到提示符。
    with asyncio.Runner() as runner:
        if args.prompt:  # headless：脚本和评测用
            print(runner.run(agent.run(args.prompt)))
            return
        agent.on("event", render)
        print(f"MyAgent · {cwd} · session {session_path.name}  (/compact /exit, Ctrl+C 中断)")
        while True:
            try:
                text = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text in ("/exit", "/quit"):
                break
            if text == "/compact":
                runner.run(agent.maybe_compact(force=True))
                continue
            if not text:
                continue
            try:
                runner.run(agent.run(text))
            except KeyboardInterrupt:
                print("\n  [已中断]")
            print()


def setup_logging(home: Path) -> Path:
    """personal 模式的日志统一交由 personal.telemetry 落盘（myagent.log + events.jsonl）。"""
    from .personal.telemetry import setup_structured_logging
    return setup_structured_logging(home)


async def run_personal(foreground: bool = True):
    """常驻网关：飞书渠道（配了就接）+ 本机渠道（pa 连这里）。同一个 PA_HOME 只能跑一个（单实例锁）。"""
    from .pa.daemon import acquire_lock
    from .personal.channels.local import LocalServer
    from .personal.clock import Clock
    from .personal.config import Config
    from .personal.gateway import Gateway
    from .personal.memory.embed import OpenAICompatEmbedder
    from .personal.memory.manager import MemoryManager
    from .personal.memory.store import MemoryStore
    from .personal.settings import Settings, Unconfigured, setup_hint

    cfg = Config.from_env()
    cfg.home.mkdir(parents=True, exist_ok=True)
    lock = acquire_lock(cfg.home)
    if lock is None:
        print(f"已经有一个网关在用 {cfg.home}（orbit status 查看）。")
        return
    log_path = setup_logging(cfg.home)
    if cfg.vault:       # 内置知识库（D70 ⑤）：首启建好 agent 的五个目录；已有 Vault 只补缺的目录，别的不碰
        from .personal.vault.kb import ensure_knowledge_base
        try:
            ensure_knowledge_base(cfg.vault)
        except OSError as e:
            print(f"知识库目录建不了（{e}），学习助理的写入会失败：在设置里换一个目录。")
    if foreground:   # 前台调试：WARNING 以上打到终端，完整日志照样落盘
        print(f"网关前台运行 · 日志 {log_path} · Ctrl+C 停止；另开终端用 pa 连上来")
    clock = Clock()
    store = MemoryStore(cfg.home / "memory.db", clock, blocked_keywords=cfg.blocked_keywords)
    missing = Settings(cfg.home).missing()
    if missing:     # D70：缺模型配置也要起来，向导和设置页靠本机渠道连网关改配置
        print(setup_hint(missing))
        main_llm = bg_llm = quarantine_llm = embedder = Unconfigured(missing)
        review_llm = None
    else:
        main_llm, bg_llm, embedder = OpenAICompatLLM(), OpenAICompatLLM(prefix="BG_LLM"), OpenAICompatEmbedder(cache=store)
        quarantine_llm = OpenAICompatLLM(
            model=os.environ.get("QUARANTINE_LLM_MODEL_ID") or os.environ.get("BG_LLM_MODEL_ID"),
            api_key=os.environ.get("QUARANTINE_LLM_API_KEY") or os.environ.get("BG_LLM_API_KEY"),
            base_url=os.environ.get("QUARANTINE_LLM_BASE_URL") or os.environ.get("BG_LLM_BASE_URL"),
            prefix="QUARANTINE_LLM",
        )
        # D81 ⑥：没配审阅模型就让网关用对话模型单独审，并标明“同模型审阅”
        review_llm = OpenAICompatLLM(
            model=os.environ["REVIEW_LLM_MODEL_ID"],
            api_key=os.environ.get("REVIEW_LLM_API_KEY") or os.environ.get("LLM_API_KEY"),
            base_url=os.environ.get("REVIEW_LLM_BASE_URL") or os.environ.get("LLM_BASE_URL"),
            prefix="REVIEW_LLM",
        ) if os.environ.get("REVIEW_LLM_MODEL_ID") else None
    memory = MemoryManager(store, embedder, bg_llm, clock,
                           mode=cfg.facts_mode, recall_k=cfg.recall_k, min_relevance=cfg.min_relevance,
                           reflect_threshold=cfg.reflect_threshold, vault_root=cfg.vault)
    channels = {}
    if cfg.feishu_app_id and cfg.feishu_app_secret:
        from .personal.channels.feishu import FeishuChannel
        channels["feishu"] = FeishuChannel(cfg.feishu_app_id, cfg.feishu_app_secret, cfg.owner_open_id)
    channels["local"] = LocalServer(cfg.home, cfg.local_port)
    from .personal.daily.venue_pool import VenuePool
    from .personal.daily.sources.arxiv import fetch_arxiv_window, search_arxiv
    papers_on = "papers" in getattr(cfg, "modules", {"papers"})        # 论文模块关了就不按目标查 arXiv
    gateway = Gateway(cfg, main_llm, memory, clock, channels, quarantine_llm=quarantine_llm,
                      venue_pool_factory=VenuePool, goal_arxiv=fetch_arxiv_window if papers_on else None,
                      review_llm=review_llm, judge_arxiv=search_arxiv if papers_on else None,
                      setup_missing=missing)
    try:
        await gateway.run_forever()
    finally:
        lock.close()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="myagent")
    ap.add_argument("mode", nargs="?", choices=["code", "personal", "gateway"], default="code")
    ap.add_argument("--foreground", action="store_true", help="gateway 模式：前台运行，日志打到终端")
    ap.add_argument("-p", "--print", dest="prompt", help="coding 模式非交互：执行一个任务，打印结果后退出")
    ap.add_argument("--resume", help="coding 模式：继续某个 session 文件")
    ap.add_argument("--yolo", action="store_true", help="coding 模式：跳过所有审批")
    args = ap.parse_args(argv)
    headless = args.mode == "gateway" and not args.foreground
    if headless or sys.stdout is None:
        _redirect_headless_output()
    elif os.name == "nt":  # 输出被重定向到文件/管道时，避免 GBK 编不出的字符让 print 崩溃
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.mode in ("personal", "gateway"):
        from .personal.settings import load_env
        load_env()      # 仓库 .env（开发用）> PA_HOME/.env（向导和设置页写的，D70）
    else:
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
    if args.mode in ("personal", "gateway"):
        logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        try:
            asyncio.run(run_personal(foreground=not headless))
        except KeyboardInterrupt:
            print("\n网关已停止。")
    else:
        run_coding(args)


def _redirect_headless_output():
    """pythonw 没有控制台，sys.stdout / stderr 是 None：第三方库一 print 就会出错。统一重定向到 PA_HOME/logs/gateway.out。"""
    from .personal.settings import load_env
    home = load_env()
    (home / "logs").mkdir(parents=True, exist_ok=True)
    out = open(home / "logs" / "gateway.out", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = out
