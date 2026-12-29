"""论文精读验收（D94）：真的去取正文，真的读，看笔记能不能用。每篇 1 次分读模型调用，约 1–3 万 token。

    python -m eval.paper_reading 2605.01687 --fetch          只取正文，不调模型
    python -m eval.paper_reading 2605.01687 1706.03762       读，笔记写到 runs/papers/；读过的不重读
    python -m eval.paper_reading --title "论文英文标题"       按标题找
    python -m eval.paper_reading 2605.01687 --fit            拿读过的笔记对照下面两张编的研究卡片（D94 ②），每篇再 1 次调用
    python -m eval.paper_reading 2605.01687 --learn ask      临时网关里接着聊两句（D94 ③），约 6 次调用；--ask 换成自己的问题
    python -m eval.paper_reading 2605.01687 --learn pick     只看挑出来的概念，1 次调用
    python -m eval.paper_reading 2605.01687 --learn quiz     挑概念、勾第一个、考考我，约 7 次调用；作答拿概念自己的说法充数，看的是流程

核对由代码做，这里报删了几条；转述对不对、有没有用，要人看。
"""
import argparse
import asyncio
import json
import os
import tempfile
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from myagent.extensions.papers import deep_read
from myagent.extensions.papers.fulltext import Fetcher, PaperError, arxiv_id
from myagent.extensions.papers.paper_text import body
from myagent.extensions.research import fit
from myagent.extensions.research.card import RELATIONS
from myagent.personal.clock import sched_zone

OUT = Path("runs/papers")
ASKS = ["它测过语音对话吗？没有的话，它的结论换到语音上还成立吗？", "那它怎么判断一次攻击算不算成功？"]        # 一句论文没讲，一句讲了
CARDS = {                                # 编的课题：一张和多轮越狱测试集近，一张和检索库泄露近，看它分不分得清
    "多轮对话的越狱提示怎么自动出题": {"problem": "怎么自动造出不重复的多轮越狱提示，用来测对话模型", "hypothesis": "先铺垫几轮再问，比一轮直接问更容易得手",
                        "design": "用两个开源模型当被测对象，看几轮之内得手的比例，再人工抽查五十段", "abandoned": "手写模板：句式太像，去重之后剩不下多少"},
    "检索库里有哪些文档能不能问出来": {"problem": "外人只靠提问，能不能判断某篇文档在不在检索库里", "hypothesis": "",
                        "design": "自己搭一个小的问答系统，只看回答不看检索结果，用准确率和误报率评", "abandoned": ""}}


async def fetch(web: Fetcher, what: dict):
    src = await web.load(**what)
    p = src.paper
    text, cut = body(p, deep_read.BODY_CHARS)
    print(f"\n{p.title or what}\n  {p.version} · {src.url} · 正文 {len(text)} 字符{'（截断）' if cut else ''} · 图 {len(p.figures)}（能显示 {len(deep_read._shown(p))}）")
    return src


async def read(llm, src):
    p, name = src.paper, arxiv_id(src.url) or "".join(c for c in src.paper.title if c.isalnum())[:40]
    if (OUT / f"{name}.json").is_file():
        print(f"\n{p.title}\n  读过了，跳过")
        return
    t = time.monotonic()
    try:
        note = await deep_read.read(llm, p)
    except PaperError as e:
        print(f"\n{p.title}\n  {e}")
        return
    counts = " ".join(f"{k}{len(v)}" for k, v in note["sections"].items())
    print(f"\n{p.title}\n  {note['short']} · {note['kind']} · 留下 {deep_read.count(note)} 条，删 {note['dropped']} 条 · {counts} · {time.monotonic() - t:.0f} 秒")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(note, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / f"{name}.md").write_text(deep_read.to_markdown(note, key=name, title=p.title, authors=p.authors, url="", read_url=src.url,
                                                         version=p.version, read_on=datetime.now(sched_zone()).strftime("%Y-%m-%d")), encoding="utf-8")


async def compare(llm, embedder, src):
    p, name = src.paper, arxiv_id(src.url)
    note = json.loads((OUT / f"{name}.json").read_text(encoding="utf-8"))
    paper = {"key": name, "title": p.title, "outline": deep_read.outline(note), "point": lambda raw: deep_read.point(p, raw),
             "paragraphs": [{"where": b.where, "heading": b.heading, "text": b.text} for b in p.readable()]}
    t, ask = time.monotonic(), llm.complete

    async def keep(*a, **kw):               # 原始输出也留一份：删得多的时候要看是哪里对不上
        raw = await ask(*a, **kw)
        (OUT / f"{name}.fit.raw.txt").write_text(raw, encoding="utf-8")
        return raw
    got = await fit.compare(SimpleNamespace(complete=keep), embedder, paper, [({"id": title, "goal": title}, card) for title, card in CARDS.items()])
    (OUT / f"{name}.fit.json").write_text(json.dumps(got, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n{p.title}（{time.monotonic() - t:.0f} 秒）")
    for title, f in got.items():
        print(f"  【{title}】{RELATIONS[f['relation']]}：{f['why']}（删 {f['dropped']} 条）")
        for b in f["borrow"]:
            print(f"    借：{b['text']}（{b['where']}）｜卡片“{b['card']}”｜改：{b['change']}")
        if f["baseline"]:
            print(f"    对比实验：{f['baseline']['label']}。{f['baseline']['why']}｜" + "；".join(f"{x['about']}：{x['text']}（{x['where']}）" for x in f["baseline"]["facts"]))
        for o in f["overlap"]:
            print(f"    撞：{o['text']}（{o['where']}）｜卡片“{o['card']}”｜往哪走：{o['way']}")


async def learn(reader, src, part: str, asks: list[str]):
    """真的对话模型走一遍“弄懂”：笔记用读过的那份，库、知识库都在临时目录。"""
    from myagent.llm import OpenAICompatLLM
    from myagent.personal.channels import Inbound

    from .nl_intents import build_gateway
    from .robust import Robust
    from .teaching import Quiet
    p, name = src.paper, arxiv_id(src.url)
    note = json.loads((OUT / f"{name}.json").read_text(encoding="utf-8"))
    main = OpenAICompatLLM()
    main.on_usage = reader.on_usage
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw = build_gateway(Path(tmp), Robust(main))
        gw.memory.llm, gw.quarantine_llm, gw.cfg.vault = Quiet(), Robust(reader), Path(tmp) / "vault"
        gw.cfg.vault.mkdir()
        lib, db, ch = gw.ext.request("papers_add").__self__.lib, gw.memory.store.db, gw.channels["fake"]
        key = f"arxiv:{name}"
        lib.folder(key).mkdir(parents=True)
        (lib.folder(key) / "text.json").write_text(json.dumps([asdict(b) for b in p.blocks], ensure_ascii=False), encoding="utf-8")
        with db:
            db.execute("INSERT INTO paper_reads(key, norm, title, short, url, state, added_at, read_at, note_json) VALUES(?,?,?,?,?,'ready',1,1,?)",
                       (key, name, p.title, note["short"], f"https://arxiv.org/abs/{name}", json.dumps(note, ensure_ascii=False)))

        async def say(text):
            await gw.handle(Inbound("fake", text))
            if gw.main_task:
                await gw.main_task
            print(f"\n我：{text}\nOrbit：{ch.replies[-1]}")
        try:
            if part == "ask":
                for i, q in enumerate(asks):
                    await say(f"聊聊论文 #1：{q}" if i == 0 else q)
                for a in db.execute("SELECT question, answer_json FROM paper_asks ORDER BY id"):
                    got = json.loads(a["answer_json"])
                    print(f"\n回原文找：{a['question']}\n  " + "\n  ".join([*(f"{x['text']}（{deep_read.cite(x)}）｜{x['hit']}" for x in got["points"]),
                                                                          f"没讲：{got['unsaid'] or '（空）'}，删 {got['dropped']} 条，全看了：{got['all']}"]))
            else:
                await gw.request({"type": "papers_share", "key": key, "want": "learning"})
                while gw.background:
                    await asyncio.gather(*gw.background)
                view = await gw.request({"type": "concepts_page", "key": key})
                print(f"\n挑出来的概念（{view['state']} {view.get('error', '')}）：")
                for it in view["items"]:
                    print(f"  {it['name']}\n    是什么：{it['what']['text']}（{it['what']['where']}）\n    怎么起作用：{it['how'] and it['how']['text']}\n    为什么值得记：{it['why']}")
                if view["items"] and part == "quiz":
                    first = view["items"][0]
                    print("\n" + (await gw.request({"type": "concepts_add", "key": key, "no": 1, "picks": "1"}))["text"])
                    await say("/测验 论文 1")
                    await say(f"我的理解是，{first['what']['text']}{first['how']['text'] if first['how'] else ''}")
                    print("\n存档：", [tuple(r) for r in db.execute("SELECT s.title, a.qtype, a.result, s.level FROM quiz_answers a JOIN spots s ON s.id = a.spot_id")])
            tools = [f"{c['function']['name']} {c['function']['arguments']}" for e in gw.main_agent().session.events if e["type"] == "message"
                     for c in e["message"].get("tool_calls") or []]
            print("\n工具：\n  " + "\n  ".join(tools))
        finally:
            db.close()


async def run(args):
    llm, used = None, []
    if not args.fetch:
        from dotenv import load_dotenv
        load_dotenv()
        from myagent.llm import OpenAICompatLLM
        pick = lambda k: os.environ.get(f"QUARANTINE_LLM_{k}") or os.environ.get(f"BG_LLM_{k}")       # 分读器用线上那份配置
        llm = OpenAICompatLLM(model=pick("MODEL_ID"), api_key=pick("API_KEY"), base_url=pick("BASE_URL"), prefix="QUARANTINE_LLM")
        llm.on_usage = used.append
    web, got = Fetcher(), []
    for what in [{"url": f"https://arxiv.org/abs/{arxiv_id(x)}"} for x in args.ids] + [{"title": t} for t in args.title]:
        try:
            got.append(await fetch(web, what))          # 取正文一篇篇来（arXiv 要求隔 3 秒），读的时候一起
        except PaperError as e:
            print(f"\n{what}：{e}")
    if args.learn:
        for src in got:
            await learn(llm, src, args.learn, args.ask or ASKS)
    elif args.fit:
        from myagent.personal.memory.embed import OpenAICompatEmbedder
        embedder = OpenAICompatEmbedder()
        await asyncio.gather(*(compare(llm, embedder, src) for src in got))
    elif llm:
        await asyncio.gather(*(read(llm, src) for src in got))
    if used:
        print(f"\n一共 {len(used)} 次调用，输入 {sum(u['prompt_tokens'] for u in used)}、输出 {sum(u['completion_tokens'] for u in used)} token")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--title", action="append", default=[])
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--fit", action="store_true")
    ap.add_argument("--learn", choices=("ask", "pick", "quiz"))
    ap.add_argument("--ask", action="append", default=[])
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
