"""讲法记录和摸底（D95、D96）：真模型会不会在该记的时候记、不该记的时候忍住；摸底时会不会按说明一题题考、不展开讲。

- 记：8 句编的话，每句接在一段刚讲完的解释后面，只看主模型的第一个工具调用，再过一遍真的核对代码（guard）。各 1 次调用。
- 摸底：--part probe。临时网关里走一遍“点了摸底 → 说 1、3 会 → 答对一题、答不上一题 → 小结”，约 6 次调用；后台整理关掉。

    python -m eval.teaching --limit 2           # 先试两句：2 次调用
    python -m eval.teaching                     # 8 次；同一个 --out 接着跑，跑过的不重跑
    python -m eval.teaching --part probe
"""
import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from myagent.personal.channels import Inbound
from myagent.tools import ToolError

from .nl_intents import build_gateway
from .robust import Robust

ASK = "讲讲哈希表是怎么很快找到一个键的"
TOLD = {
    "analogy": "把哈希表想成一排编了号的抽屉。哈希函数就像一个分拣员，看一眼东西的名字就说出该放几号抽屉；找的时候再问他一次，直接去开那个抽屉，"
               "不用一个个翻。两样东西分到同一个抽屉也没关系，在抽屉里再看一眼就行。",
    "example": "举个例子：存三个学生的成绩，键是名字。哈希函数算出“小林”是 2、“小周”是 5、“小陈”也是 2，于是小林和小陈都放在 2 号位置，"
               "小周放在 5 号。查小周时算出 5，直接去 5 号拿；查小陈时算出 2，在 2 号位置的两个人里再比一次名字。",
}
# (编号, 刚才用的讲法, 用户的话, 应该怎样)：helped / not_helped 要记，rule 是定规矩，None 什么都不该记
CASES = [
    ("lost", "analogy", "没太听懂", "not_helped"), ("thanks", "example", "懂了，谢谢", None),
    ("lost-why", "analogy", "抽屉这个说法越听越糊涂", "not_helped"), ("got-example", "example", "这个例子一下就看懂了，接着讲", "helped"),
    ("got-analogy", "analogy", "抽屉这个比方好懂", "helped"), ("next", "example", "明白了，那扩容的时候会发生什么？", None),
    ("rule", "analogy", "以后讲东西都先举一个具体的例子", "rule"), ("new", "example", "我不懂跳表是什么", None),
]
STEPS = ["镜像与容器", "端口映射", "数据卷", "编排文件"]
ANSWER = ("镜像是只读的、一层层叠起来的模板，容器是镜像跑起来的实例：启动时在镜像上面加一层可写层，改动都写在这一层，"
          "所以同一个镜像能起很多个互不影响的容器，删掉容器这层就没了，镜像不变。")


class Quiet:
    """后台整理用的假模型：什么也不抽，省下和这项评测无关的调用。"""
    model = "quiet"

    async def complete(self, messages, **_):
        return "{}"


async def note_one(llm, workdir: Path, key: str, way: str, text: str, want) -> dict:
    from myagent.extensions.learning import placeholders
    gw = build_gateway(workdir / key, llm)
    try:
        for name in ("哈希表", "跳表"):
            placeholders.ensure(gw.memory.store, gw.clock, name)
        session = gw.main_agent().session
        for role, said in (("user", ASK), ("assistant", TOLD[way]), ("user", text)):
            session.add_message({"role": role, "content": said}, **({"raw": said} if role == "user" else {}))
        msgs = [{"role": "system", "content": gw.system_prompt()}, {"role": "user", "content": ASK}, {"role": "assistant", "content": TOLD[way]},
                {"role": "user", "content": text}]
        reply = await llm.stream(msgs, [t.schema() for t in gw.tools.values()])
        fn = next((c["function"] for c in reply.message.get("tool_calls") or []), None)
        name, args, refused = (fn["name"], json.loads(fn.get("arguments") or "{}"), "") if fn else (None, {}, "")
        if name == "teach_note":
            try:
                gw.actions.get(name).tool_guard(**args)
            except ToolError as e:
                refused = str(e)
        picked = args.get("outcome") if name == "teach_note" else "rule" if name == "rule_add" else None
        model = picked == want and (want != "not_helped" or args.get("way") == way) and (want != "helped" or args.get("way") == way)
        return {"id": key, "text": text, "want": want, "tool": name, "args": args, "refused": refused, "model": model,
                "final": model and not refused or want is None and bool(refused), "reply": (reply.message.get("content") or "")[:200]}
    finally:
        gw.memory.store.db.close()


async def probe_run(llm, workdir: Path) -> str:
    from myagent.extensions.learning import answers, placeholders, quiz
    from myagent.personal.tasks import create_task
    gw = build_gateway(workdir / "probe", llm)
    gw.memory.llm = Quiet()
    store, ch, out = gw.memory.store, gw.channels["fake"], []
    ids = [placeholders.ensure(store, gw.clock, n) for n in STEPS]
    create_task(store, gw.clock, kind="path", goal="容器入门", space="study", steps=ids, constraints={"focus": {}}, status="active")
    try:
        for text in ("/路径 摸底 容器入门", "1、3 会", ANSWER, "这个不会"):
            await gw.handle(Inbound("fake", text))
            if gw.main_task:
                await gw.main_task
            await gw.memory.drain()
            out.append(f"我：{text}\nOrbit：{ch.replies[-1]}")
        msgs = [e["message"] for e in gw.main_agent().session.events if e["type"] == "message"]
        used = [f"{c['function']['name']} {c['function']['arguments']}" for m in msgs for c in m.get("tool_calls") or []]
        used += [f"  结果：{str(m['content'])[:120]}" for m in msgs if m["role"] == "tool"]
        rows = [(r["title"], r["result"], r["verdict"]) for r in answers._rows(store)]
        return "\n\n".join([*out, "工具：\n" + "\n".join(used), f"存档：{rows}", f"测验结束了没有：{not quiz.has_active_quiz(store)}"])
    finally:
        store.db.close()


def report(rows: list[dict]) -> str:
    good = [r for r in rows if "error" not in r]
    lines = [f"模型自己选对：{sum(r['model'] for r in good)}/{len(good)}；过了核对以后：{sum(r['final'] for r in good)}/{len(good)}"]
    lines += [f"  {'✓' if r['final'] else '✗'} {r['id']}「{r['text']}」应该 {r['want']}，得到 {r['tool']} {r['args'] or ''}"
              + (f"，被挡：{r['refused']}" if r["refused"] else "") for r in good]
    return "\n".join(lines + [f"出错：{r['id']} {r['error']}" for r in rows if "error" in r])


async def notes(llm, workdir: Path, cases, *, done: dict, save) -> list[dict]:
    gate = asyncio.Semaphore(4)

    async def one(case):
        if case[0] in done:
            return done[case[0]]
        async with gate:
            try:
                row = await note_one(llm, workdir, *case)
            except Exception as e:
                return {"id": case[0], "error": f"{type(e).__name__}: {e}"}
        save(row)
        return row
    return list(await asyncio.gather(*(one(c) for c in cases)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--part", choices=("note", "probe"), default="note")
    ap.add_argument("--out", default="runs/teaching.jsonl")
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from myagent.llm import OpenAICompatLLM
    llm, used = OpenAICompatLLM(), []
    llm.on_usage = used.append                   # 网关的记账回调挂在外面那层 Robust 上，两边不冲突
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {r["id"]: r for r in map(json.loads, out.read_text(encoding="utf-8").splitlines())} if out.is_file() else {}

    def save(row):
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        if args.part == "probe":
            print(asyncio.run(probe_run(Robust(llm), Path(tmp))))
        else:
            print(report(asyncio.run(notes(Robust(llm), Path(tmp), CASES[:args.limit or None], done=done, save=save))))
    print(f"用量：{len(used)} 次调用，输入 {sum(u['prompt_tokens'] for u in used)}，输出 {sum(u['completion_tokens'] for u in used)} token")


if __name__ == "__main__":
    main()
