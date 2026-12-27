"""社交邀约评测（D85 ⑫）：合成用例走真的网关，对不对全由代码核对，不用模型当裁判。

每条用例写明那天的日程、任务、目标、行程和正确答案：撞上哪几类事、建议选哪种、哪些是假设、该不该先问。
走的流程：转述或贴原文 → 决定卡 → 照建议选 → 对方答应 →（有的用例）日历上又多了事 → 晚间核对。看四件事：
漏掉的冲突（目标 0）、建议对不对、要用户拿主意几次（目标不超过 2 次，日历后来又变了的另加一次）、日历标题有没有进会话。

    python -m eval.invites                      # 离线：模型那一步用例里写好，只测代码，不花钱
    python -m eval.invites --live --only a,b    # 听懂用户的话交给真模型；每条约 2 次调用、1.5–2 万 token，先少跑几条

没测的：车次是假的（每小时一趟，开一小时），行程不排（交给差旅 agent 那一步直接当没排出来）。
用例和规则是同一个人写的，离线全对只说明规则按设想的在跑，不说明建议合用户的心意；那个看真实使用时的 `/邀约 成绩`。
"""
import argparse
import asyncio
import dataclasses
import json
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

CASES = Path(__file__).with_name("invites_cases.jsonl")
START = datetime(2026, 12, 25, 12, 0)            # 周五；“下周五”是元旦
FIXED_GOAL = "eval-goal"


def load_cases(path: Path = CASES) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def ics(events) -> str:
    """[标题, 开始, 结束, 重复规则?]；只有日期的是全天事项。"""
    at = lambda s: f";TZID=Asia/Shanghai:{s}" if "T" in s else f";VALUE=DATE:{s}"        # noqa: E731
    rows = [f"BEGIN:VEVENT\nUID:{i}\nSUMMARY:{e[0]}\nDTSTART{at(e[1])}\nDTEND{at(e[2])}\n" + (f"RRULE:{e[3]}\n" if len(e) > 3 else "") + "END:VEVENT\n"
            for i, e in enumerate(events)]
    return "BEGIN:VCALENDAR\n" + "".join(rows) + "END:VCALENDAR\n"


class Trains:
    """每小时一趟，开一小时。天气不查。"""
    hotel_price_source = "未接入"

    def connected(self):
        outer = self

        class Ctx:
            async def __aenter__(self):
                return outer

            async def __aexit__(self, *exc):
                return False
        return Ctx()

    async def geocode(self, place):
        raise _down()

    weather = pois = hotel_quotes = geocode

    async def train_search(self, a, b, day, after="00:00", *, before="24:00", spread=False):
        rows = [{"code": f"G{100 + h}", "from": a, "to": b, "depart": f"{h:02d}:00", "arrive": f"{h + 1:02d}:00", "duration": "01:00", "price": {"二等座": 73.0}}
                for h in range(6, 22) if after <= f"{h:02d}:00" <= before]
        if not rows:
            raise _down()
        return rows


def _down():
    from myagent.extensions.travel.travel_sources import SourceError
    return SourceError("评测里不查")


def build(workdir: Path, llm, q_llm, case: dict):
    from myagent.llm import FakeLLM
    from myagent.personal import goals
    from myagent.personal.channels import FakeChannel
    from myagent.personal.clock import FakeClock
    from myagent.personal.config import Config
    from myagent.personal.gateway import Gateway
    from myagent.personal.memory.embed import HashEmbedder
    from myagent.personal.memory.manager import MemoryManager
    from myagent.personal.memory.store import MemoryStore
    from myagent.personal.tasks import create_task

    clock = FakeClock(START)
    store = MemoryStore(workdir / "memory.db", clock)
    memory = MemoryManager(store, HashEmbedder(), FakeLLM(completions=lambda m: {"facts": []}), clock, min_relevance=0.9)      # 后台记忆不是这里要测的，不花钱
    cfg = Config(home=workdir / "home", modules={"learning", "ledger", "calendar", "travel", "invites"}, ext={"PA_HOME_CITY": "上海", "CAL_ICS_URLS": "https://cal.example/x.ics"})
    cfg.home.mkdir(parents=True, exist_ok=True)
    events = case.get("calendar") or []

    def fetch(url):
        if events == "down":
            raise OSError("日历打不开")
        return ics([*events, *calendar_later])
    calendar_later: list = []
    opts = {"cal_fetcher": fetch, "sources": Trains(), "llm": FakeLLM()}            # 差旅 agent 的剧本是空的：一调就算没排出来
    channel = FakeChannel("fake")
    hooks = [(m, m.on_usage) for m in {id(llm): llm, id(q_llm): q_llm}.values()]
    gw = Gateway(cfg, llm, memory, clock, {"fake": channel}, quarantine_llm=q_llm, ext_opts={k: dict(opts) for k in ("life", "travel", "invites")})
    for m, hook in hooks:        # 网关会换上写临时库的用量记录器，换回调用方自己的
        m.on_usage = hook
    channel.gateway = gw
    book, tz = gw.ext.command("/邀约").__self__.book, clock.now().tzinfo
    ts = lambda s: datetime.fromisoformat(s).replace(tzinfo=tz).timestamp()          # noqa: E731
    if t := case.get("trip"):
        d = date.fromisoformat(t[0])
        create_task(store, clock, kind="trip", goal=f"去{t[2]}", space="life", status="active", deadline=ts(f"{d}T09:00"),
                    constraints={"place": t[2], "start": t[0], "end": (d + timedelta(days=t[1] - 1)).isoformat(), "days": t[1]})
    if t := case.get("task"):
        create_task(store, clock, kind="path", goal=t[0], space="study", status="active", deadline=ts(t[1]))
    if t := case.get("mail"):
        store.add_reminder("m1", t[0], ts(t[1]), "mail")
    if t := case.get("goal"):
        goals.TEMPLATES[FIXED_GOAL] = dataclasses.replace(goals.TEMPLATES["learning"], summary=lambda s, c, g: g["constraints"]["fixed"])
        create_task(store, clock, kind="goal", goal=t[0], space="study", status="active", deadline=ts("2027-01-20T00:00"),
                    constraints={"template": FIXED_GOAL, "fixed": {"done": 0, "total": t[1], "days_left": t[2], "behind": 0, "passed": False}})
    if t := case.get("invite"):
        book.save(book.add(), stage="waiting", who=t[0], day=date.fromisoformat(t[1]), data={"ask": {"who": t[0], "day": t[1], "city": "上海"}})
    return gw, channel, book, calendar_later


def scripted(case: dict):
    """离线：模型该怎么填，用例里写好了。"""
    from myagent.llm import FakeLLM
    if "paste" in case:
        return FakeLLM(), FakeLLM(completions=[case["args"]])
    call = {"id": "c1", "type": "function", "function": {"name": "invite_check", "arguments": json.dumps(case["args"], ensure_ascii=False)}}
    return FakeLLM([{"tool_calls": [call]}, "看卡片"]), FakeLLM()


def judge(case: dict, got: dict) -> list[str]:
    """和答案比，返回不对的地方。got 是 observe 出来的。"""
    gold, bad = case["gold"], []
    if "missing" in gold:
        if got["missing"] != gold["missing"]:
            bad.append(f"该问 {gold['missing']}，实际 {got['missing']}")
        return bad
    if got["missing"] or not got["rec"]:
        return [f"没算出来（还差 {got['missing']}）"]
    for k in ("day", "start", "city", "late"):
        if k in gold and got[k] != gold[k]:
            bad.append(f"{k} 应为 {gold[k]}，实际 {got[k]}")
    for k, name in (("clash", "冲突"), ("soft", "代价")):
        want, have = sorted(gold.get(k, [])), sorted(got[k])
        if want != have:
            bad.append(f"{name}应为 {want}，实际 {have}")
    if got["rec"] != gold["rec"]:
        bad.append(f"建议应为 {gold['rec']}，实际 {got['rec']}（{got['rec_label']}）")
    if "assumed" in gold and sorted(got["assumed"]) != sorted(gold["assumed"]):
        bad.append(f"假设应为 {gold['assumed']}，实际 {got['assumed']}")
    if gold.get("unchecked", False) != got["unchecked"]:
        bad.append("没核对到日历" + ("没有写明" if gold.get("unchecked") else "写错了"))
    return bad


async def run_case(case: dict, workdir: Path, llm=None, q_llm=None) -> dict:
    from myagent.personal.channels import Inbound
    if llm is None:
        llm, q_llm = scripted(case)
    gw, ch, book, later = build(workdir, llm, q_llm or llm, case)
    row = {"id": case["id"], "about": case["about"]}

    async def settle():
        while gw.background:
            await asyncio.gather(*list(gw.background), return_exceptions=True)
    try:
        if "paste" in case:
            row["reply"] = await gw.command(f"/邀约 {case['paste']}", channel="fake")
        else:
            await gw.handle(Inbound("fake", case["say"]))
            if gw.main_task:
                await gw.main_task
            row["reply"] = ch.replies[-1] if ch.replies else ""
        await settle()
        inv = next(iter(book.list("asking", "deciding")), None)          # 事先放进去的那条是“等朋友回话”，不会混进来
        if inv is None:
            return {**row, "bad": ["没有记成邀约"], "missed": 0, "extra": 0, "asks": 0, "leak": False}
        d = inv["data"]
        go = (d.get("options") or [{"impacts": []}])[0]["impacts"]
        rec = next((o for o in d.get("options") or [] if o["key"] == inv["rec"]), {})
        missing = [] if inv["stage"] == "deciding" else [k for k in ("day", "city") if not d["ask"].get(k)]
        got = {"missing": missing, "day": inv["day"] and inv["day"].isoformat(), "start": (d.get("eff") or {}).get("start"), "city": (d.get("eff") or {}).get("city"),
               "clash": [x["kind"] for x in go if x["level"] == "hard"], "soft": [x["kind"] for x in go if x["level"] == "soft"], "rec": inv["rec"],
               "rec_label": rec.get("label", ""), "assumed": list((d.get("eff") or {}).get("assumed") or {}), "unchecked": d.get("calendar", "ok") != "ok", "late": 0}
        asks = 0 if missing else 1
        if inv["rec"] and inv["rec"] != "decline":                       # 照建议走完
            await gw.command(f"/邀约 {inv['id']} 选 {[o['key'] for o in d['options']].index(inv['rec']) + 1}", channel="fake")
            await gw.command(f"/邀约 {inv['id']} 答应了", channel="fake")
            await settle()
            n = len(book.get(inv["id"])["data"]["todos"])
            later += case.get("later", [])
            await gw.ext.command("/邀约").__self__.before.evening()
            now = book.get(inv["id"])["data"]
            got["late"], asks = len(now["todos"]) - n, now["asks"]
        titles = [e[0] for e in [*(case.get("calendar") or []), *case.get("later", [])] if isinstance(e, list)]
        log = json.dumps(gw.main.session.events if gw.main else [], ensure_ascii=False)
        want, have = case["gold"].get("clash", []), got["clash"]
        return {**row, "got": got, "bad": judge(case, got), "asks": asks, "limit": 2 + bool(got["late"]), "leak": any(t in log for t in titles),
                "missed": sum(max(0, want.count(k) - have.count(k)) for k in set(want)) + max(0, case["gold"].get("late", 0) - got["late"]),
                "extra": sum(max(0, have.count(k) - want.count(k)) for k in set(have)) + max(0, got["late"] - case["gold"].get("late", 0))}
    finally:
        gw.memory.store.db.close()           # Windows：不关库，临时目录删不掉


async def run_cases(cases: list[dict], root: Path, llm=None, q_llm=None) -> list[dict]:
    """一条条跑：目标模板那张表全进程共用，同时开两个网关会互相清掉。"""
    rows = []
    for case in cases:
        (root / case["id"]).mkdir(parents=True, exist_ok=True)
        try:
            rows.append(await run_case(case, root / case["id"], llm, q_llm))
        except Exception as e:               # 单条失败不拖垮整次评测，单独计数
            rows.append({"id": case["id"], "about": case["about"], "error": f"{type(e).__name__}: {str(e)[:200]}"})
    return rows


def report(rows: list[dict], meta: dict) -> str:
    ok = [r for r in rows if "error" not in r]
    decided = [r for r in ok if r["asks"]]
    over = [r for r in decided if r["asks"] > r["limit"]]
    lines = ["# 社交邀约评测（D85）", "", *(f"- {k}：{v}" for k, v in meta.items()), "",
             f"- 全对：{sum(not r['bad'] for r in ok)} / {len(ok)}",
             f"- 漏掉的冲突：{sum(r['missed'] for r in ok)} 处（目标 0），多报 {sum(r['extra'] for r in ok)} 处",
             f"- 要用户拿主意：平均 {sum(r['asks'] for r in decided) / (len(decided) or 1):.1f} 次，超过目标的 {len(over)} 条",
             f"- 日历标题进了会话：{sum(r['leak'] for r in ok)} 条",
             f"- 出错（不计入分母）：{len(rows) - len(ok)} 条", ""]
    lines += [f"- ✗ {r['id']}（{r['about']}）：{'；'.join(r['bad'])}" for r in ok if r["bad"]]
    lines += [f"- 出错：{r['id']}，{r['error']}" for r in rows if "error" in r]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="听懂用户的话交给真模型，要花钱")
    ap.add_argument("--only", default="", help="只跑这些 id，逗号分开")
    ap.add_argument("--out", default="runs/invites")
    args = ap.parse_args()
    only = {x for x in args.only.split(",") if x}
    cases = [c for c in load_cases() if not only or c["id"] in only]
    llm = q_llm = None
    usage, meta = defaultdict(int), {"用例": f"{len(cases)} 条", "模型": "离线，模型那一步写好"}
    if args.live:
        import os

        from dotenv import load_dotenv
        load_dotenv()
        from myagent.llm import OpenAICompatLLM

        from .foolproof import RobustLLM

        def count(u):
            for k in ("prompt_tokens", "completion_tokens"):
                usage[k] += int(u.get(k) or 0)
            usage["calls"] += 1
        env, raw = os.environ.get, OpenAICompatLLM()
        pick = lambda k: env(f"QUARANTINE_LLM_{k}") or env(f"BG_LLM_{k}")        # noqa: E731  分读器用线上那份配置
        q_raw = OpenAICompatLLM(model=pick("MODEL_ID"), api_key=pick("API_KEY"), base_url=pick("BASE_URL"), prefix="QUARANTINE_LLM") if pick("MODEL_ID") else raw
        raw.on_usage = q_raw.on_usage = count
        llm, q_llm = RobustLLM(raw), RobustLLM(q_raw)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        rows = asyncio.run(run_cases(cases, Path(tmp), llm, q_llm))
    if args.live:
        meta |= {"模型": f"{raw.model}，分读器 {q_raw.model}", "模型调用": f"{usage['calls']} 次，输入 {usage['prompt_tokens']} / 输出 {usage['completion_tokens']} tokens"}
    from myagent.personal.clock import Clock
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    name, text = out / f"{Clock().now():%Y%m%d-%H%M%S}{'-live' if args.live else ''}", report(rows, meta)
    name.with_suffix(".jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    name.with_suffix(".md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
