"""测试夹具：假时钟、假模型路由、一键搭好的 Gateway。全部不联网。"""
import asyncio
import contextlib
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import sys
import zipfile
from datetime import datetime
from functools import partial
from pathlib import Path

from myagent.llm import FakeLLM
from myagent.personal.channels import FakeChannel
from myagent.personal.clock import FakeClock
from myagent.personal.config import Config
from myagent.personal.daily.planner import plan_capacity
from myagent.personal.daily.quarantine import ingest
from myagent.personal.gateway import Gateway
from myagent.personal.memory.embed import HashEmbedder
from myagent.personal.memory.manager import MemoryManager
from myagent.personal.memory.store import MemoryStore
from myagent.tools import make_tools

FREEZING = []       # 正在拷目录：conftest 里“步骤中途不许写文件”的检查先放行
SLY = []            # 没标 outside、却动了文件的工具写的是哪个文件：有就算测试没过


def freeze(src, dst):
    """把磁盘上的目录整个拷一份：等于程序在这一刻被杀，从副本重新起一个网关就是重启（D97）。"""
    FREEZING.append(1)
    try:
        shutil.copytree(src, dst)
    finally:
        FREEZING.pop()


# 每类后台调用的 prompt 里都有一句独特的话，路由靠它分辨
MARKERS = {
    "extract": "记忆抽取器",
    "update": "维护用户的长期记忆库",
    "episode": "事件记忆",
    "concept": "学习对话里抽取",
    "questions": "高层问题",
    "insights": "高层洞察",
    "summary": "工作交接单",
    "dream": "画像归并整理器",
    "skill_draft": "Skill 起草器",
    "trip_params": "差旅参数补全器",
    "spot_evidence": "掌握度证据分类器",
    "path": "学习路径规划助手",
    "tidy": "要搬进规则表",
    "follow": "连带检查器",
}
DEFAULTS = {"extract": {"facts": []}, "update": {"ops": []}, "episode": {"episodes": []},
            "concept": {"concepts": []}, "questions": {"questions": []},
            "insights": {"insights": []}, "summary": "## Goal\n(fake summary)", "dream": {"ops": []},
            "skill_draft": {"name": "", "description": "", "steps": [], "tools": [], "stop": ""},
            "trip_params": {"start": None, "days": None, "place": None, "purpose": None},
            "spot_evidence": {"evidences": []}, "path": {"topic": "", "outcome": "", "steps": [], "dropped": []}, "tidy": {"rules": [], "rest": {}},
            "follow": {"places": []}}


class Router:
    """给后台模型用的假 complete()：按 prompt 类型取剧本，没有剧本就回默认值。记下每次收到的请求。"""

    def __init__(self, **scripts):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.calls: dict[str, list] = {k: [] for k in MARKERS}

    def __call__(self, messages):
        text = "\n".join(m["content"] for m in messages)
        for kind, marker in MARKERS.items():
            if marker in text:
                self.calls[kind].append(messages)
                queue = self.scripts.get(kind)
                item = queue.pop(0) if queue else DEFAULTS[kind]
                item = item(messages) if callable(item) else item
                return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        raise AssertionError(f"Router 不认识这个请求: {text[:200]}")


class OfflineSources:
    """差旅数据源的离线替身（D58）：默认什么都查不到，测试按需覆盖。"""

    def __init__(self, trains=None, pois=None, weather=None, connect_error=None, quotes=None):
        self.trains, self.poi_rows, self.weather_rows = trains or {}, pois or {}, weather
        self.connect_error = connect_error
        self.quotes = quotes                  # 实时房价（OTA 适配器的替身）；None = 没接入
        self.hotel_price_source = "假 OTA" if quotes is not None else "未接入"
        self.calls: list[tuple] = []
        self.windows: list[tuple] = []        # 每次查车次的 (before, spread)

    def connected(self):
        outer = self

        class Ctx:
            async def __aenter__(self):
                if outer.connect_error:
                    raise outer.connect_error
                return outer

            async def __aexit__(self, *exc):
                return False
        return Ctx()

    async def geocode(self, place):
        from myagent.extensions.travel.travel_sources import SourceError
        if self.weather_rows is None and not self.poi_rows:
            raise SourceError("离线测试")
        return {"name": place, "admin": "", "lat": 31.2, "lon": 121.5}

    async def weather(self, geo, start, days, today):
        from myagent.extensions.travel.travel_sources import SourceError
        if self.weather_rows is None:
            raise SourceError("离线测试")
        return self.weather_rows

    async def pois(self, geo, kind):
        from myagent.extensions.travel.travel_sources import SourceError
        if kind not in self.poi_rows:
            raise SourceError("离线测试")
        return self.poi_rows[kind]

    async def train_search(self, a, b, day, after="00:00", *, before="24:00", spread=False):
        from myagent.extensions.travel.travel_sources import SourceError
        self.calls.append((a, b, day.isoformat(), after))
        self.windows.append((before, spread))
        rows = self.trains.get((a, b, day.isoformat()))
        if not rows:
            raise SourceError("离线测试")
        return rows

    async def hotel_quotes(self, city, check_in, check_out):
        from myagent.extensions.travel.travel_sources import SourceError
        if self.quotes is None:
            raise SourceError("没有接入实时房价数据源（需要飞猪 / 途牛等 OTA 的 key）")
        return self.quotes


def plan_for(messages, **over) -> str:
    """假差旅 agent：从最近一次给它的行程信息里取日期，每天排一条下午的自由活动。"""
    text = "\n".join(str(m.get("content") or "") for m in messages if m["role"] == "user")
    dates = json.loads(re.findall(r'"dates": (\[[^\]]*\])', text)[-1])
    plan = {"summary": "离线测试行程", "outbound": None, "return": None,
            "hotel": {"name": None, "area": "市中心", "price_per_night": None, "source": "建议"},
            "days": [{"date": d, "items": [{"start": "14:00", "end": "16:00", "title": "自由活动", "place": "市中心",
                                            "kind": "activity", "source": "建议", "cost": 0}]} for d in dates],
            "budget": {"transport": 0, "hotel": 300 * (len(dates) - 1), "food": 0, "tickets": 0, "other": 0},
            "notes": ["车次需自行查询"], "packing": ["电脑"]}
    plan.update(over)
    return json.dumps(plan, ensure_ascii=False)


def call(id_, name, **args):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def goal_templates():
    """两种目标由扩展登记（D83）；不搭网关、只测目标框架的测试也要有。扩展目录被拿掉时就少一种。"""
    from myagent.personal import goals
    for name, module in (("research", "research.tracking"), ("learning", "learning.goal")):
        with contextlib.suppress(ImportError):
            goals.TEMPLATES[name] = importlib.import_module(f"myagent.extensions.{module}").TEMPLATE


def handler(gw, command):
    """这条斜杠命令背后的扩展对象：测试要直接碰它的后台流程时用。"""
    return gw.ext.command(command).__self__


def ask_page(gw, type_, **kw):
    """像桌面端那样问一次页面。处理函数不等别的东西，所以一步就跑完，事件循环里外都能直接调。"""
    try:
        gw.request({"type": type_, "req": 7, **kw}).send(None)
    except StopIteration as e:
        return e.value
    raise AssertionError(f"{type_} 没有一步跑完")


def safe_write_vault_file(root, store, rel_path, content, *, note_id, kind, title, clock=None):
    """知识点笔记由学习扩展写（顺带建索引），其他的底座直接写。"""
    if kind == "spot":
        from myagent.extensions.learning.notes import write_spot
        return write_spot(root, store, clock, rel_path, content, note_id=note_id, title=title)
    from myagent.personal.vault import safe_write_vault_file as write
    return write(root, store, rel_path, content, note_id=note_id, kind=kind, title=title)


def feed_calendar(gw, fetch):
    """日历订阅的假下载：fetch(url) → ICS 原文。生活、差旅、邀约三个扩展都读日历。"""
    for name in ("life", "travel", "invites"):
        gw.ext.opts.setdefault(name, {})["cal_fetcher"] = fetch


def make_memory(tmp, router=None, *, start=datetime(2026, 10, 25, 10, 0), **kw):
    clock = FakeClock(start)
    store = MemoryStore(Path(tmp) / "memory.db", clock)
    bg = FakeLLM(completions=router or Router())
    memory = MemoryManager(store, HashEmbedder(), bg, clock, min_relevance=0.0, **kw)
    goal_templates()
    return memory, clock


class FakeBox:
    """假沙箱：副本放在临时目录里，解包和取改动用的是沙箱里那份真代码，只是不隔离。真的隔离由 tests/test_sandbox_real.py 和 eval/escape.py 测。"""
    calls = []          # 停过、歇过、删过哪些
    memory, cloud = "4G", False

    def __init__(self, id_, project, *, home, cloud=False):
        self.id, self.dir, self.denied, self.sites, self.cloud = id_, home / id_, [], set(), cloud
        self.keys, self.spent, self.used = [], [], {}

    def _in(self):
        from myagent.extensions.coding.linux import inside          # 拿掉这个扩展的目录也要能跑别的测试
        self.dir.mkdir(parents=True, exist_ok=True)
        inside.WS = Path(os.path.realpath(self.dir))
        return inside

    async def put(self, data):
        self._in().put(data)

    async def tool(self, name, args):
        return await make_tools(self.dir)[name].call(**args)

    async def shell(self, command, timeout=120):
        return await make_tools(self.dir)["shell"].call(command=command, timeout=timeout)

    async def changes(self, before):
        return self._in().changed(before)

    async def once(self, code, given, timeout, need=""):
        """跑一段代码：不隔离，别的和真的一样。用的是测试环境里的 python，装没装库不管。"""
        import subprocess
        self.dir.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(given)) as z:
            z.extractall(self.dir)
            before = {i.filename: hashlib.sha256(z.read(i)).hexdigest() for i in z.infolist()}
        try:
            r = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=self.dir, capture_output=True, timeout=timeout)
            rc, text = r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            rc, text = None, ""
        told, data = self._in().changed(before)
        FakeBox.calls.append(("once", self.id, need, sorted(before)))
        shutil.rmtree(self.dir, ignore_errors=True)
        return {**told, "code": rc, "seconds": 0.1, "text": text}, data

    async def allow(self, sites):
        self.sites = set(sites)

    async def stop(self):
        FakeBox.calls.append(("stop", self.id))

    async def rest(self):
        FakeBox.calls.append(("rest", self.id))

    async def drop(self):
        FakeBox.calls.append(("drop", self.id))
        shutil.rmtree(self.dir, ignore_errors=True)

    async def drop_deps(self):
        FakeBox.calls.append(("deps", self.id))


def coding(gw):
    """编码扩展的 Work。"""
    return gw.ext.loaded["coding"].cards["coding_job"].__self__


async def coded(gw):
    """等后台的编码任务都做完、卡片也送出去。"""
    work = coding(gw)
    while work.task and not work.task.done():
        await asyncio.wait([work.task])
    for _ in range(5):
        await asyncio.sleep(0)


def make_gateway(tmp, script, router=None, *, approvals=(), channels=None, start=datetime(2026, 10, 25, 10, 0),
                 travel_llm=None, travel_sources=None, **cfg_kw):
    memory, clock = make_memory(tmp, router, start=start)
    cfg = Config(home=Path(tmp) / "home", **cfg_kw)
    cfg.home.mkdir(parents=True, exist_ok=True)
    channels = channels or {"fake": FakeChannel("fake", approvals)}
    llm = FakeLLM(script)
    sources, planner = travel_sources or OfflineSources(), travel_llm or FakeLLM(script=plan_for)
    gw = Gateway(cfg, llm, memory, clock, channels,
                 ext_opts={"travel": {"llm": planner, "sources": sources}, "invites": {"llm": planner, "sources": sources},
                           "coding": {"box": partial(FakeBox, home=Path(tmp) / "boxes")}})
    for ch in channels.values():
        ch.gateway = gw
    return gw, llm, memory, clock, channels


# ---------------- 早晚报：骨架在底座，内容由扩展交，所以都走一个真的 Gateway ----------------
def feed(gw, *, raw_items=(), cal_info=None):
    """给早报喂假数据：raw_items 按 source 分给论文 / 邮件扩展，cal_info 是今天的日程和空闲时间。"""
    for name in ("papers", "mail"):
        gw.ext.opts.setdefault(name, {})["raw_items"] = list(raw_items or ())
    if cal_info is not None:
        async def calendar():
            return cal_info
        gw.jobs.day = calendar


def gateway_on(store, clock, llm=None, quarantine_llm=None, *, cfg=None, embedder=None, raw_items=(), cal_info=None):
    """直接在已有的库上搭网关。embedder 默认没有：论文只按词面排序。"""
    home = Path(store.db.execute("PRAGMA database_list").fetchone()[2]).parent / "home"
    cfg = cfg or Config(home=home)
    cfg.home.mkdir(parents=True, exist_ok=True)
    memory = MemoryManager(store, HashEmbedder(), quarantine_llm or FakeLLM(), clock, min_relevance=0.0)
    gw = Gateway(cfg, llm or FakeLLM(), memory, clock, {"fake": FakeChannel("fake")}, quarantine_llm=quarantine_llm)
    memory.embedder = embedder
    feed(gw, raw_items=raw_items, cal_info=cal_info)
    return gw


def _flat(msg):
    return {**msg, "items": msg["items"].get("items", []), "plan": msg["items"].get("plan", [])}


async def build_morning_brief(cfg, store, llm, quarantine_llm, clock, *, raw_items=None, cal_info=None, embedder=None):
    gw = gateway_on(store, clock, llm, quarantine_llm, cfg=cfg, embedder=embedder, raw_items=raw_items, cal_info=cal_info)
    return _flat(await gw.jobs.morning(deliver=False))


async def compose_evening_checkin(store, llm, clock):
    return _flat(await gateway_on(store, clock, llm).jobs.evening(deliver=False))


def plan_candidates(store, clock):
    return gateway_on(store, clock).plan_candidates()


def select_daily_plan(store, clock, *, free_info=None):
    return gateway_on(store, clock).plan_candidates()[:plan_capacity(free_info)]


async def ingest_daily_sources(store, quarantine_llm, clock, *, raw_items):
    from myagent.extensions.mail.deadlines import saver
    return await ingest(store, quarantine_llm, clock, raw_items, on_new=saver(store, clock))


async def say(gw, text, channel="fake"):
    """模拟用户发一条消息，并等这个 run 和它触发的后台记忆任务都结束。"""
    from myagent.personal.channels import Inbound
    await gw.handle(Inbound(channel, text))
    if gw.main_task:
        await gw.main_task
    await gw.memory.drain()


def profile_overview(store, clock, *, modules=None, plan=()):
    """“我的画像”页的数据：骨架在底座，学习那部分由学习扩展交。"""
    from myagent.extensions.learning import profile
    from myagent.personal.profile_view import overview
    return overview(store, clock, [profile.page(store, clock, plan)] if modules is None or "learning" in modules else [])
