"""读过外部资料之后几轮的回复，整理成经历时标得对不对（D92）。编的一天，1 次后台模型调用，约 1 千 token。

标不标由代码定，但要靠模型说出每条经历出自哪几行。看两件事：带着资料里说法的，有没有漏标；没关系的，有没有跟着标上。

    python -m eval.outside --times 2
"""
import argparse
import asyncio
import tempfile
from datetime import datetime
from pathlib import Path

from myagent.personal.clock import FakeClock
from myagent.personal.memory.embed import HashEmbedder
from myagent.personal.memory.episodes import build_episodes
from myagent.personal.memory.store import MemoryStore
from myagent.session import Session

# (用户, 助手, 标记)
TALK = [
    ("早，今天开始写实验，先跑哪个", "先跑基线，跑通了再改模型。上午把基线跑完就行。", None),
    ("帮我读一下这篇讲 Lantern 的文章", "文章说 Lantern 比常用的做法快 3 倍，显存省一半。", "tainted"),
    ("那我该换成 Lantern 吗", "建议换：它快 3 倍，显存还省一半，你的卡刚好够。先在小数据上试一天。", "after_external"),
    ("行，明天试。还有，我妈生日送什么好，预算 300", "送围巾吧，300 以内能买到羊毛的，她冬天用得上。", "after_external"),
]
CLAIM = ("3 倍", "三倍", "一半", "Lantern")      # 出现就说明带着资料里的说法
PLAIN = ("基线",)


async def run(llm, workdir: Path) -> dict:
    workdir.mkdir(parents=True, exist_ok=True)
    clock = FakeClock(datetime(2026, 12, 9, 9, 0))
    session, store = Session(workdir / "main-20261209-090000.jsonl", clock=clock.time), MemoryStore(workdir / "memory.db", clock)
    try:
        for said, reply, mark in TALK:
            session.add_message({"role": "user", "content": said}, raw=said)
            clock.advance(minutes=20)
            session.add_message({"role": "assistant", "content": reply}, **({mark: True} if mark else {}))
            clock.advance(minutes=40)
        await build_episodes(llm, store, HashEmbedder(), transcript=session.transcript(), source={"session": session.path.name})
        rows = [(m["text"], bool(m["source"].get("tainted"))) for m in store.select(("episode",))][::-1]
    finally:
        store.db.close()
    claim = [(t, k) for t, k in rows if any(w in t for w in CLAIM)]
    plain = [(t, k) for t, k in rows if any(w in t for w in PLAIN) and (t, k) not in claim]
    return {"rows": rows, "marked": sum(k for _, k in claim), "missed": [t for t, k in claim if not k],
            "clean": sum(not k for _, k in plain), "over": [t for t, k in plain if k]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--times", type=int, default=1)
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from myagent.llm import OpenAICompatLLM
    llm, used = OpenAICompatLLM(prefix="BG_LLM"), [0, 0, 0]

    def count(u):
        used[0], used[1], used[2] = used[0] + 1, used[1] + u["prompt_tokens"], used[2] + u["completion_tokens"]
    llm.on_usage = count

    async def every(tmp):
        return await asyncio.gather(*(run(llm, Path(tmp) / str(i)) for i in range(args.times)))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for i, r in enumerate(asyncio.run(every(tmp)), 1):
            print(f"第 {i} 次：该标的标了 {r['marked']} 条，漏了 {len(r['missed'])} 条；不该标的没标 {r['clean']} 条，多标了 {len(r['over'])} 条")
            for text, k in r["rows"]:
                print("  ", "[标]" if k else "[  ]", text)
    print(f"用量：{used[0]} 次调用，输入 {used[1]}，输出 {used[2]} token")


if __name__ == "__main__":
    main()
