"""动态扩展（D84）：桌面端的“动态”页。每天三批，后台写好放在页面里，不发提醒、不占主动消息配额，用户想看时自己点开。

focus.py 想看什么（主旨、话题、目标），sources.py、hn.py 和 github.py 取数，pick.py 打分挑选，write.py 分读并写成短文（reader.py 读网页），
posts.py 存取和口味，discuss.py 读一遍原文再讨论，config.py 读 feed.toml。
"""
import logging
from datetime import timedelta

from . import config, discuss, focus
from .posts import Posts
from .write import FeedError, write_batch

log = logging.getLogger("myagent.feed")
SLOTS = {"feed-morning": "08:00", "feed-afternoon": "15:00", "feed-evening": "20:00"}      # follow-builders 在北京时间下午两点半左右更新
STATE_KV = "feed_state"           # {slot, at, n, failed, error, tried}
TRIAL_DAYS = 14                   # 试用两周，指标就算这么长
RETRY = 600                       # 没写成的，隔这么久再打开页面才重试


def register(orbit):
    f = Feed(orbit)
    for id_, at in SLOTS.items():
        orbit.job(id_, f.start_due, kind="daily", at=at, quiet=True)
    orbit.tool(discuss.make_tool(orbit, f.posts))
    orbit.on("running", lambda: focus.running(f.store))
    orbit.on("restore", lambda key, data: focus.restore(f.store, data))
    orbit.on("startup", f.start_due)          # 开机只补最近一批
    orbit.request(["feed_overview"], f.overview)
    orbit.request(["feed_act"], lambda msg: {"type": "feed_act", **f.posts.act(int(msg["id"]), str(msg.get("act")), str(msg.get("reason") or ""))})
    orbit.request(["feed_seen"], f.seen)
    orbit.request(["feed_unless"], f.unless)
    orbit.request(["feed_write"], f.write_now)
    orbit.request(["feed_split"], f.split, slow=True)
    orbit.request(["feed_focus"], f.save_focus)
    orbit.request(["feed_goal"], f.switch_goal)


class Feed:
    def __init__(self, orbit):
        self.orbit, self.store, self.clock = orbit, orbit.store, orbit.clock
        self.posts = Posts(orbit.store, orbit.clock)
        self.task = None                      # 正在写的那一批，同时只有一批
        config.carry_over(orbit.home)

    # ---------------- 写 ----------------
    def state(self) -> dict:
        return self.store.kv_get(STATE_KV) or {}

    def slot(self) -> str:
        """现在应该已经写好的是哪一批：最近一个过了点的。"""
        now = self.clock.now()
        past = [at for at in SLOTS.values() if at <= now.strftime("%H:%M")]
        day = now if past else now - timedelta(days=1)
        return f"{day:%Y-%m-%d} {past[-1] if past else max(SLOTS.values())}"

    def writing(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self) -> bool:
        """放后台写，不挡别的定时任务和页面。已经在写、或者这个进程不联网，返回 False。"""
        if self.writing() or not (self.orbit.online or "fetcher" in self.orbit.opts):
            return False
        self.task = self.orbit.spawn(self.write(), "feed-batch")
        return True

    def start_due(self) -> bool:
        st = self.state()
        return st.get("slot") != self.slot() and self.clock.time() - st.get("tried", 0) >= RETRY and self.start()

    async def write(self):
        orbit, st, slot, now = self.orbit, self.state(), self.slot(), self.clock.time()
        try:
            with orbit.tracer.span("feed", "batch", attrs={"slot": slot}) as sp:
                res = await write_batch(self.posts, self.clock, config.load(orbit.home), quarantine_llm=orbit.quarantine_llm,
                                        llm=orbit.bg_llm, embedder=orbit.memory.embedder, fetcher=orbit.opts.get("fetcher"))
                sp.set_attr("posts", res["n"])
            st = {"slot": slot, "at": now, **res}
        except Exception as e:
            log.exception("feed batch %s failed", slot)
            st = {**st, "tried": now, "error": str(e) if isinstance(e, FeedError) else f"{type(e).__name__}：{str(e)[:120]}"}
        self.store.kv_set(STATE_KV, st)

    # ---------------- 页面 ----------------
    def overview(self, msg: dict) -> dict:
        self.start_due()                      # 刚打开这个扩展、或者上次没写成：点开页面就写
        st = self.state()
        return {"type": "feed_overview", "posts": self.posts.shown(), "writing": self.writing(), "less": self.posts.less(),
                "focus": focus.view(self.store), "stats": self.posts.stats(TRIAL_DAYS), "times": list(SLOTS.values()), "last": st.get("at"), "failed": st.get("failed", []), "error": st.get("error", "")}

    def seen(self, msg: dict) -> dict:
        self.posts.seen([int(i) for i in msg.get("ids") or []][:200])
        return {"type": "feed_seen"}

    def unless(self, msg: dict) -> dict:
        self.posts.drop_less(str(msg.get("group")), str(msg.get("value")))
        return {"type": "feed_unless", "less": self.posts.less()}

    async def split(self, msg: dict) -> dict:
        """只拆不存：页面拿到话题再调 feed_focus 存。"""
        return {"type": "feed_split", **await focus.split(self.orbit.bg_llm, self.store, msg.get("text"))}

    def save_focus(self, msg: dict) -> dict:
        focus.save(self.store, msg.get("text"), msg.get("topics"), msg.get("avoid"))
        return {"type": "feed_focus", "focus": focus.view(self.store)}

    def switch_goal(self, msg: dict) -> dict:
        focus.switch_goal(self.store, str(msg.get("id")), bool(msg.get("on")))
        return {"type": "feed_goal", "focus": focus.view(self.store)}

    def write_now(self, msg: dict) -> dict:
        if not self.start() and not self.writing():
            raise ValueError("这个进程不联网，写不了动态")
        return {"type": "feed_write", "writing": True}
