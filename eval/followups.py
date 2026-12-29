"""连带检查（D100）：改了主意，照着旧想法在跑的几处找不找得全、会不会误伤不相干的。

20 条编的用例（followups_cases.py），走真的路径：抽取事实那次调用认改动 → 代码挑沾边的 → 后台模型逐处判断 → 代码核对。
只查不改。对照不用跑：D100 之前没有这一步，记忆更新了，这些东西一处都不会动。

    python -m eval.followups --limit 2                         # 先试两条，约 4 次后台调用
    python -m eval.followups --out runs/followups.jsonl        # 全部，每条 1 到 2 次；同一个 --out 接着跑
    python -m eval.followups --held --out runs/followups_held.jsonl      # 另外 8 条，只用来验证
    python -m eval.followups --replay runs/followups_replay    # 拿自己库里的记忆更新重放，只在本机看，不要提交
"""
import argparse
import asyncio
import json
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from myagent.personal import focus, places, rules
from myagent.personal.follow import TODO, line
from myagent.personal.goals import parse_deadline
from myagent.personal.memory.facts import extract_facts
from myagent.personal.scheduler import Job
from myagent.personal.tasks import create_task

from .followups_cases import CASES, HELD
from .nl_intents import build_gateway
from .robust import Robust
from .rules import run_all


def build(gw, case: dict) -> dict[str, str]:
    """摆好一条用例里的东西，返回 {名字: Place 的 key}。"""
    store, clock, keys = gw.memory.store, gw.clock, {}
    gw.cfg.notes_write_dir = folder = gw.cfg.home / "notes"
    folder.mkdir(exist_ok=True)
    book, blocks, topics = places.FileBook(store, clock), {}, []
    for text, level in case.get("focus", ()):
        focus.change(store, clock, text=text, level=level)
    for n, x in enumerate(case["world"]):
        name, kind = x["name"], x["kind"]
        if kind in "jr":
            gw.reminders.add(Job(name=name, prompt=x["text"], kind="daily", at="21:00", handler="agent" if kind == "j" else "reminder", id=f"c{n}"))
            keys[name] = f"job:c{n}"
        elif kind == "p":
            with store.db:
                store.db.executemany("INSERT INTO spots(id, title, level, half_life_days, importance, created_at) VALUES(?,?,0,1.0,1.0,?)",
                                     [(f"s{n}-{i}", t, clock.time()) for i, t in enumerate(x["steps"])])
            keys[name] = "task:" + create_task(store, clock, kind="path", goal=name, space="study", steps=[f"s{n}-{i}" for i in range(len(x["steps"]))], status="active")["id"]
        elif kind == "g":
            keys[name] = "task:" + create_task(store, clock, kind="goal", goal=name, space="life", deadline=parse_deadline(x["until"], clock),
                                               constraints={"template": "learning"}, status="active")["id"]
        elif kind == "l":
            blocks.setdefault(x["block"], []).append(name)
            keys[name] = f"line:{x['block']}:{places.digest(name)[:10]}"
        elif kind == "u":
            keys[name] = f"rule:{rules.add(store, clock, rules.check(store, text=name, occasion=x['occasion'], quote='以后' + name))['id']}"
        elif kind == "f":
            (folder / name).write_text(x["text"] + "\n", encoding="utf-8")
            book.wrote(folder / name)
            keys[name] = f"file:{folder / name}"
        else:
            topics.append({"name": name, "terms": [x["term"]]})
            keys[name] = f"feed:{name}"
    for label, lines in blocks.items():
        store.set_block(label, "\n".join(lines), actor="user")
    if topics:
        store.kv_set("feed_brief", {"text": "随便看看", "topics": topics, "avoid": []})
    return keys


async def one(bg, embedder, workdir: Path, case: dict) -> dict:
    gw = build_gateway(workdir / case["id"], bg)
    store, clock, session = gw.memory.store, gw.clock, gw.main_agent().session
    gw.follow.wake = lambda: None                    # 只查不改，也不发卡片
    gw.memory.embedder = gw.memory.retriever.embedder = embedder
    try:
        keys = build(gw, case)
        ready = {p.key for p in places.inventory(gw)}
        assert set(keys.values()) <= ready, f"没摆好：{set(keys.values()) - ready}"
        session.add_message({"role": "user", "content": case["say"]}, raw=case["say"])
        await extract_facts(bg, store, gw.memory.retriever, embedder, clock, context=[], source={}, session=session, watchers=gw.memory.watchers,
                            user_turns=[{"text": case["say"], "ts": clock.time()}])
        todo = store.kv_get(TODO) or []
        rows = await gw.follow.look(todo) if todo else []
        return {"id": case["id"], "say": case["say"], "changed": [t["what"] for t in todo], **score(case, keys, rows)}
    finally:
        store.db.close()


def score(case: dict, keys: dict, rows: list[dict]) -> dict:
    """该改的改对几处，不该动的动了几处。"""
    got, names = {r["key"]: r for r in rows}, {k: n for n, k in keys.items()}
    right, wrong = [], {}
    for name, want in case["want"].items():
        r = got.get(keys[name])
        do = want if isinstance(want, str) else want["do"]
        if r is None:
            wrong[name] = "漏了"
        elif r["state"] == "tip" or do not in ("any", r["do"]):
            wrong[name] = f"应该 {do}，得到 {r['state'] if r['state'] == 'tip' else r['do']}（{r['why']}）"
        elif do == "edit" and (want["gone"] in r["new"] or want["has"] not in r["new"]):
            wrong[name] = f"改成了：{r['new'][:80]}"
        else:
            right.append(name)
    extra = [names.get(k, k) for k in got if names.get(k) not in case["want"] and names.get(k) not in case.get("maybe", ())]
    return {"want": len(case["want"]), "right": right, "wrong": wrong, "extra": extra, "said": [line(r) for r in rows]}


def report(rows: list[dict]) -> str:
    good = [r for r in rows if "error" not in r]
    asked, quiet = [r for r in good if r["want"]], [r for r in good if not r["want"]]
    n, ok = sum(r["want"] for r in asked), sum(len(r["right"]) for r in asked)
    out = [f"改了主意的 {len(asked)} 条：认出 {sum(bool(r['changed']) for r in asked)} 条；该跟着改的 {n} 处，改对 {ok} 处；一处不漏也没误伤的 "
           f"{sum(not r['wrong'] and not r['extra'] for r in asked)} 条",
           f"没改主意的 {len(quiet)} 条：没有误报的 {sum(not r['extra'] for r in quiet)} 条；不相干的被误伤 {sum(len(r['extra']) for r in good)} 处"]
    for r in good:
        if r["wrong"] or r["extra"] or (r["want"] and not r["changed"]):
            out.append(f"  ✗ {r['id']}「{r['say']}」认出：{r['changed']}；{r['wrong'] or ''}；误伤：{r['extra']}")
    return "\n".join(out + [f"出错：{r['id']} {r['error']}" for r in rows if "error" in r])


# ---------------- 拿自己的记录重放 ----------------
def spans(db) -> list[tuple]:
    """记忆被更新过的那几段话：(什么时候, 会话, 从第几条, 到第几条)，去重，旧的在前。"""
    out = {}
    for r in db.execute("SELECT e.ts, m.source FROM memory_events e JOIN memories m ON m.id = e.memory_id WHERE e.op = 'UPDATE' ORDER BY e.ts"):
        src = json.loads(r[1] or "{}")
        if src.get("session") and src.get("events"):
            out.setdefault((src["session"], *src["events"]), r[0])
    return [(ts, *k) for k, ts in out.items()]


async def replay(bg, embedder, out: Path, limit: int):
    """每一段更新过记忆的话重新认一遍、查一遍，对着现在还在跑的东西。真的库只读，拷一份再用；结果只写在本机。"""
    from myagent.personal.config import Config
    from myagent.personal.channels import FakeChannel
    from myagent.personal.clock import FakeClock, sched_zone
    from myagent.personal.gateway import Gateway
    from myagent.personal.memory.manager import MemoryManager
    from myagent.personal.memory.store import MemoryStore
    from myagent.session import Session
    real = Config.from_env()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = Path(tmp) / "home"
        shutil.copytree(real.home / "sessions", home / "sessions")
        shutil.copy(real.home / "cron.json", home / "cron.json")
        src = sqlite3.connect(f"file:{(real.home / 'memory.db').as_posix()}?mode=ro", uri=True)
        copy = sqlite3.connect(home / "memory.db")
        src.backup(copy)
        todo = spans(copy)
        copy.close()
        src.close()
        clock = FakeClock(datetime.now(sched_zone()).replace(tzinfo=None))
        store = MemoryStore(home / "memory.db", clock)
        gw = Gateway(Config(home=home, notes_roots=real.notes_roots, notes_write_dir=real.notes_write_dir, ext=real.ext), bg,
                     MemoryManager(store, embedder, bg, clock), clock, {"fake": FakeChannel("fake")})
        gw.follow.wake, rows = lambda: None, []
        try:
            print(f"更新过记忆的有 {len(todo)} 段话，现在还在跑的有 {len(places.inventory(gw))} 处")
            for ts, name, start, stop in todo[-limit:] if limit else todo:
                session = Session(home / "sessions" / name)
                turns = session.user_turns(start, stop)
                store.kv_set(TODO, None)
                if not turns:
                    continue
                await extract_facts(bg, store, gw.memory.retriever, embedder, clock, context=session.transcript(max(0, start - 12), start)[-6:], source={},
                                    session=session, watchers=[gw.follow], user_turns=turns, mode="add_only")
                found = store.kv_get(TODO) or []
                got = await gw.follow.look(found) if found else []
                rows.append({"at": f"{datetime.fromtimestamp(ts, sched_zone()):%m-%d %H:%M}", "said": [t["text"][:300] for t in turns],
                             "changed": [(t["quote"], t["what"]) for t in found], "places": [line(r) for r in got]})
                (out / "rows.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        finally:
            store.db.close()
    hit = [r for r in rows if r["changed"]]
    print(f"重放 {len(rows)} 段：认出改了主意 {len(hit)} 段，其中 {sum(bool(r['places']) for r in hit)} 段现在还有东西照着旧的在跑，共 {sum(len(r['places']) for r in hit)} 处。"
          f"\n原文在 {out / 'rows.json'}，只在本机看。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--held", action="store_true", help="跑留着验证的 8 条，不照着它们调")
    ap.add_argument("--only", default="", help="只跑名字里带这个词的")
    ap.add_argument("--out", default="runs/followups.jsonl")
    ap.add_argument("--replay", default="", help="拿自己库里的记录重放，结果写到这个目录")
    args = ap.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    from myagent.llm import OpenAICompatLLM
    from myagent.personal.clock import Clock
    from myagent.personal.memory.embed import OpenAICompatEmbedder
    from myagent.personal.memory.store import MemoryStore
    bg, used = OpenAICompatLLM(prefix="BG_LLM"), {"calls": 0, "in": 0, "out": 0}

    def count(u):
        used["calls"] += 1
        used["in"] += u["prompt_tokens"]
        used["out"] += u["completion_tokens"]
    bg.on_usage = count
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {r["id"]: r for r in map(json.loads, out.read_text(encoding="utf-8").splitlines())} if out.is_file() else {}

    def save(row):
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cache = MemoryStore(Path(tmp) / "emb.db", Clock())
        embedder = Robust(OpenAICompatEmbedder(cache=cache))
        if args.replay:
            asyncio.run(replay(Robust(bg), embedder, Path(args.replay), args.limit))
        else:
            picked = [c for c in (HELD if args.held else CASES) if re.search(args.only, c["id"])][:args.limit or None]
            print(report(asyncio.run(run_all([(c["id"], lambda c=c: one(Robust(bg), embedder, Path(tmp), c)) for c in picked], done=done, save=save))))
        cache.db.close()
    print(f"用量：{used['calls']} 次调用，输入 {used['in']}，输出 {used['out']} token")


if __name__ == "__main__":
    main()
