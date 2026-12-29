"""在沙箱里做编码任务，从派出去到合回原项目（D98）。

派活（start）记进账本就返回，对话接着聊；后台一次做一件，后面的排队（_drain）。做一件是：
复制（pack.py）→ 编码子 agent 在副本里做（box.py，里面不逐条审批）→ 拿回改动、发卡片（view.py）→ 用户点了“合进来”才写原项目（merge.py）。
原项目在用户点头之前一个字节都不动，所以做到一半被强行结束，重启后可以放心接着做（D97），不用先问。

要留着的都在账本里：排队、用量、用户插的话。内存里的只有 Now，丢了也接得上：账本里还写着“正在做”的，就是断在半路的。
"""
import asyncio
import io
import logging
import os
import re
import secrets
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ...agent import Agent
from ...compaction import estimate_tokens
from ...personal.ext import ToolError
from ...personal.memory.text import check_verbatim
from ...personal.onboarding import brief_error
from ...prompt import build_system_prompt, load_skills
from ...session import Session
from ...tools import SECRET_NAME, External
from . import direct, merge, view
from .box import Box, BoxDown, box_tools
from .cloud import CloudBox
from .jobs import ACTIVE, CLOUD, HALTED, HELD, STATES, Jobs
from .linux.proxy import NAME, SITES
from .pack import digest, env_keys, fake, pack, pick

log = logging.getLogger("myagent.ext")
KEEP_DAYS, DEPS_DAYS = 7, 30            # 没合的结果留几天；一个项目多久没用，装过的依赖就删
DAY = 86400
LIMIT = 1_000_000                       # 一件最多用多少输入 token，到了停下来问用户；同意接着做就再给这么多
STEPS = 300                             # 管花费的是上面那个，这里只防它原地打转
WAITS = (60, 300)                       # 连不上模型这类：过多久再试。中间又做成了几步的，重新数
CALLS = 50                              # 项目自己的一个密钥，一件任务里最多用几次，到了再问
LEFT_KV, DEPS_KV = "coding_left_boxes", "coding_deps"      # 没删掉的副本 {沙箱: 项目}；哪些项目可能装过依赖 {项目: 最近一次用}

ENVIRONMENT = """<environment>
cwd: /ws
os: Linux, an isolated sandbox{where}. This is NOT the user's computer: they work on Windows.
shell: bash
date: {today}
</environment>

<sandbox>
- /ws 是用户项目的一份副本。你做完后，用户看过改动才会合回原项目；不要提交 git，也不用管怎么合。
- 这里的 git 仓库只有一个起点，没有项目原来的历史。git status、git diff 能看你改了什么。
- 没有带进来的文件：{left}。用到它们的地方测不了，不要自己造一份假的来凑，汇报时写明“没测：……，因为……”。
- 里面没有任何密钥。有几个文件里的密钥已经换成了假的，不要改那几行，也不要去找真的。
- 能连的只有软件包站（PyPI、npm、crates.io、Go、conda、Maven）和 GitHub，都走已经设好的代理，只能下载：推送、发布在这里做不了。别的网站要用 open_site 请用户放行。
{keys}- {deps}依赖装在 /deps，不要装进 /ws。没有 pip：先运行 get-uv，再 uv venv /deps/venv（要别的 Python 版本加 --python 3.11），
  然后 uv pip install …；之后 python 就是这个环境里的。要 Node：uv pip install nodejs-wheel。
- 只能在 Windows 上跑的（PowerShell、pywin32、桌面程序……）在这里测不了：照样改，汇报时写明“没测：……”。
- 用户在 Windows 上：不要建只差大小写的文件，不要用符号链接，文件名里不要有 < > : " | ? *。
- 你在后台跑，用户不在旁边看。他中途可能插一句话进来，照着做。整件任务的输入 token 有上限，每走一步，前面的内容都会再算一遍：大文件只读用得到的几行，输出很长的命令只看最后一段。
</sandbox>"""

KEYS = """- 项目的 .env 没有带进来，里面有这些密钥：{names}。必须真的连上外面的服务才能验证时，用 use_key 请用户同意；能用假数据测的不要申请。
  同意后环境变量里会有一个同名的假值，直接用就行，发出去时在沙箱外面换成真的。{open}
"""
NO_KEYS = "- 项目自己的密钥不送上云端：要真的调用外面服务的地方测不了，汇报时写明“没测：……”。\n"
DEPS = "/deps 会留给这个项目以后的任务用，先看看里面是不是已经装过。"
CLOUD_DEPS = "这台机器只有 512 MB 内存、只给这件任务用，装东西挑小的，一次少开几个进程。"

AGAIN = """
这份副本里已经有上一次的改动，用户还没有合进原项目，现在让你在它的基础上接着改。先用 git diff 看看改了什么。
上一次的任务：{task}"""

WHY = {"paused": "你用的 token 到过上限，停下来问了用户，他同意接着做。", "stopped": "你做到一半时停下过，用户现在让你接着做。",
       "ready": "你做到一半时停下来给用户看过，他让你接着做。"}
CUT = "你做到一半时断过，现在接着做。"


class Full(Exception):
    """用量到上限了。"""


class Meter:
    """套在模型外面数输入 token，记进账本；用满了就不再问模型。"""

    def __init__(self, llm, jobs: Jobs, id_: int):
        self._llm, self._jobs, self._id = llm, jobs, id_

    def __getattr__(self, name):
        return getattr(self._llm, name)

    def _add(self, tokens: int):
        self._jobs.save(self._id, spent=self._jobs.get(self._id)["spent"] + tokens)

    async def stream(self, messages, tools, on_delta=lambda kind, text: None):
        job = self._jobs.get(self._id)
        if job["spent"] >= job["budget"]:
            raise Full
        reply = await self._llm.stream(messages, tools, on_delta=on_delta)
        self._add(reply.prompt_tokens or estimate_tokens(messages))
        return reply

    async def complete(self, messages, **kw):       # 压缩上文也要花钱。到没到上限等下一步再看，不然这一步白压了
        text = await self._llm.complete(messages, **kw)
        self._add(estimate_tokens(messages))
        return text


@dataclass
class Now:
    """正在做的这一件：给人看做到哪了，叫停、插话也靠它找到子 agent。"""
    id: int
    since: float
    step: int = 0
    doing: str = "准备沙箱"
    span: object = None         # 执行轨迹里的这一条
    coder: Agent | None = None
    box: object = None
    closing: bool = False       # 做完了，正在取回改动：这时插话来不及了
    stopped: bool = False       # 用户叫停的。不是的话，被取消就是网关要关、扩展要重新加载，留着以后接着做
    over: asyncio.Event = field(default_factory=asyncio.Event)

    def on_event(self, type_: str, data: dict):
        if type_ == "agent_start":
            self.coder.hold_inbox = True        # 还没轮到看的插话在账本里存着，被取消时不用抢着写进日志
        elif type_ == "step_start":
            self.step, self.doing = self.step + 1, "正在想"
        elif type_ == "tool_start":
            self.doing = view.doing(data["name"], data["args"])


class Work:
    def __init__(self, orbit):
        self.orbit, self.clock = orbit, orbit.clock
        self.jobs = Jobs(orbit.store, orbit.clock, orbit.data)
        self.logs = orbit.home / "subagents"
        self.make_box = orbit.opts.get("box") or (Box if orbit.online else no_box)      # 测试换成假的
        self.make_cloud = orbit.opts.get("cloud") or (self._cloud if orbit.online else no_box)
        self.lock = orbit.opts.setdefault("lock", asyncio.Lock())       # 扩展重新加载后还是同一把：前一个停干净了，这一个才开始
        self.now: Now | None = None
        self.task: asyncio.Task | None = None
        self.deciding = asyncio.Lock()          # 卡片、命令、任务页都能点：一个办完再办下一个，不会合两遍

    # ---------------- 派活 ----------------
    def start(self, ws: Path, task: str, context: str, follow: int | None, cloud: bool = False) -> str:
        """记进账本、排上队就返回。先存记号再记账：断在中间，重做这一步时认得出已经记过了。"""
        ask = self.orbit.saved_step().get("ask") or f"{CLOUD if cloud else 'job-'}{secrets.token_hex(6)}"
        self.orbit.save_step(ask=ask)
        origin = self.orbit.asked_from()
        if (job := self.jobs.asked(ask)) is None:
            if follow:
                job = self._follow(follow, ws, task, context, ask, origin)
            else:
                job = self.jobs.add(ws, task, ask, ask=ask, context=context, origin=origin, budget=LIMIT)
        self.wake()
        return (f"编号 {job['id']}：{self._place(job)}。在后台的{'云端' if job['cloud'] else ''}沙箱里改一份副本，原项目没有动。做完、或者要用户拿主意时，他会收到卡片。\n"
                "现在用一两句话告诉用户派出去了、编号是几，可以接着聊别的。不要等它，不要反复查，也不要说已经改好了。")

    def _follow(self, n: int, ws: Path, task: str, context: str, ask: str, origin: str) -> dict:
        old = self.jobs.get(n)
        if old is None:
            raise ToolError(f"没有编号 {n}。不填 job 重新派一件。")
        if old["state"] in ACTIVE:
            raise ToolError(f"编号 {n} {STATES[old['state']]}，不用再派一次。用户要补一句的，用 coding_change 转给它。")
        if old["state"] not in HELD:
            raise ToolError(f"编号 {n} 的结果不能接着改（{STATES[old['state']]}）。不填 job 重新派一件。")
        if old["ws"] != ws:
            raise ToolError(f"编号 {n} 是 {old['ws']} 的，和 workspace 对不上")
        if self._halfway(old):
            return self._queue(old, task, ask=ask, origin=origin)
        return self._queue(old, ask=ask, origin=origin, task=task, context=context, log="", said=[])

    @staticmethod
    def _halfway(job: dict) -> bool:
        """没做完的：接着做是在原来那份日志上往下走；做完了的再改，是另起一份。"""
        return job["state"] in HALTED or job["state"] == "ready" and bool(job["result"].get("unfinished"))

    def _queue(self, job: dict, words: str = "", **cols) -> dict:
        """把一件停着的、做完的重新排上队。原来的样子记在 back 里：还没轮到就不要了的，放回去。"""
        back = {k: job[k] for k in ("state", "rev", "task", "context", "log", "said")}
        said = [*job["said"], *([{"n": len(job["said"]) + 1, "text": words}] if words else [])]
        return self.jobs.save(job["id"], **{"said": said, **cols, "state": "queued", "queued_at": self.clock.time(), "rev": job["rev"] + 1,
                                            "budget": job["spent"] + LIMIT, "result": {**job["result"], "back": back}})

    def _place(self, job: dict) -> str:
        n = self.jobs.ahead(job)
        return f"排上队了，前面还有 {n} 件" if n else "正在做" if job["state"] == "running" else "马上开始"

    def go_on(self, job: dict, origin: str | None = None) -> str:
        """用户说停着的那件接着做。"""
        if job["state"] in ACTIVE:
            return f"编号 {job['id']} {STATES[job['state']]}。"
        if not (job["state"] in HELD and self._halfway(job)):
            return f"编号 {job['id']} {STATES[job['state']]}，没有要接着做的。要再改，直接跟我说改什么。"
        job = self._queue(job, origin=origin or job["origin"])
        self.wake()
        return f"编号 {job['id']}：{self._place(job)}。"

    # ---------------- 后台一件一件做 ----------------
    def wake(self):
        """有活就开始做。派了活、网关起来、扩展重新加载之后都叫一声。"""
        if (self.task is None or self.task.done()) and self.jobs.next():
            self.task = self.orbit.run_aside(self._drain(), "coding")

    async def _drain(self):
        async with self.lock:
            while job := self.jobs.next():
                now = self.now = Now(job["id"], self.clock.time())
                try:
                    with self.orbit.tracer.span("coding", "job", attrs={"job": job["id"]}) as now.span:
                        await self._do(job["id"])
                except asyncio.CancelledError:
                    if not now.stopped:
                        raise
                    asyncio.current_task().uncancel()
                    self.jobs.save(job["id"], state="stopped", result={**self.jobs.get(job["id"])["result"], "why": "你停下的"})
                finally:
                    now.coder = None
                    self.now = None
                    now.over.set()
                if now.box and self.jobs.get(job["id"])["state"] in HELD:       # 网关要关的走不到这里：云端的过一会儿会自己暂停
                    await self._rest(now.box)

    @staticmethod
    async def _rest(box):
        try:
            await box.rest()
        except (ToolError, BoxDown) as e:
            log.warning("云端的沙箱 %s 没有马上暂停，等它自己停：%s", box.id, e)

    def box(self, id_: str, ws: Path):
        return (self.make_cloud if id_.startswith(CLOUD) else self.make_box)(id_, ws)

    def _cloud(self, id_: str, ws: Path) -> CloudBox:
        if not (key := self.orbit.setting("E2B_API_KEY")):
            raise ToolError(NO_CLOUD)
        return CloudBox(id_, ws, key=key)

    async def _do(self, n: int):
        tries, spent = 0, -1
        while True:
            try:
                return await self._work(self.jobs.get(n))
            except Full:
                return self._halt(n, "paused", f"给它的{view.tokens(LIMIT)}输入 token 用完了", "用量到了上限")
            except ToolError as e:
                return self._halt(n, "stopped", str(e), "出错了")
            except Exception as e:
                log.exception("编码任务 %s 出错", n)
                why, used = str(e) if isinstance(e, BoxDown) else brief_error(e, timeout=None), self.jobs.get(n)["spent"]
                tries, spent = tries + 1 if used == spent else 1, used
                if tries > len(WAITS):
                    return self._halt(n, "stopped", why, "出错了")
                self.now.doing = f"{why}，{WAITS[tries - 1] // 60} 分钟后再试"
                await self.clock.sleep(WAITS[tries - 1])

    async def _work(self, job: dict):
        n, now, back = job["id"], self.now, job["result"].get("back") or {}
        cut = job["state"] == "running"
        slug = re.sub(r"[^\w]+", "-", job["task"])[:24].strip("-") or "task"
        name = job["log"] or f"{self.clock.now():%Y%m%d-%H%M%S}-{n}-{job['rev']}-{slug}.jsonl"
        job, now.closing = self.jobs.save(n, state="running", log=name), False
        box = now.box = self.box(job["box"], job["ws"])
        if cut:
            await box.stop()                        # 上次断掉时那条命令可能还在跑
        job = await self._enter(job, box)
        session = Session(self.logs / name, clock=self.clock.time)
        have = {} if job["cloud"] else env_keys(job["ws"], job["left"])
        box.keys = self._keys(job, have)
        tools = box_tools(box, lambda host, why: self._open_site(n, box, host, why), (lambda name, host, why: self._use_key(n, box, name, host, why)) if have else None)
        opened = "、".join(f"{k['name']}（{k['host']}，还能用 {max(0, k['max'] - self._used(job, k['name'], box))} 次）" for k in box.keys)
        system = build_system_prompt(job["ws"], load_skills(job["ws"]), ENVIRONMENT.format(
            today=self.clock.now().date(), left=view.left_out(job["left"]) or "没有", where=" (a cloud VM)" if job["cloud"] else " (Ubuntu)", deps=CLOUD_DEPS if job["cloud"] else DEPS,
            keys=NO_KEYS if job["cloud"] else KEYS.format(names="、".join(have), open=f"已经同意的：{opened}。" if opened else "") if have else ""))
        coder = Agent(Meter(self.orbit.llm, self.jobs, n), tools, session, system, max_steps=STEPS, name="coder")
        coder.on("event", now.on_event)
        begin = (now.span.attrs.get("events") or [len(session.events)])[0]
        now.step = sum((e.get("message") or {}).get("role") == "assistant" for e in session.events)
        report = direct.finished(session) if session.span() else None
        if session.span():
            prompt = direct.RESTARTED.format(why=CUT if cut else WHY.get(back.get("state"), CUT), half=direct.cut_at(self.orbit, session, tools), changed="")
        else:
            prompt = direct.BRIEF.format(task=job["task"], context=job["context"] or "（无）")
            if back.get("log") and back["log"] != name:       # 做完了又要改的：副本是上次的，日志另起一份
                prompt += AGAIN.format(task=back["task"])
        heard = {e["said"] for e in session.events if "said" in e}          # 听没听到以日志为准
        for s in self.jobs.get(n)["said"]:
            if s["n"] not in heard:
                coder.steer(s["text"], said=s["n"])
                report = None
        if report is None:
            now.coder = coder
            try:
                report = await self.orbit.run_coder(coder, prompt, sealed=True, aside=True)
            finally:
                now.coder = None
                self._count(n, box)
                now.span.attrs.update(session=f"subagents/{name}", events=[begin, len(session.events)])
            if direct.finished(session) is None:
                raise ToolError(f"走了 {STEPS} 步还没做完，可能在原地打转。先看看改了什么，再决定要不要接着做")
        now.closing, now.doing = True, "取回改动"
        await self._finish(job, box, session, report)

    def _halt(self, n: int, state: str, why: str, short: str):
        """停在半路，等用户决定。why 给用户看；short 给主模型看，不带沙箱里来的话。"""
        job = self.jobs.get(n)
        self._tell({"state": state, "result": {**job["result"], "why": why}}, n, lambda j: view.halted_card(j, LIMIT))
        self.orbit.note(f"编码任务 {view.about(job)}：没做完，{short}，停下来了。卡片已经给用户，接不接着做由他点。")

    def _tell(self, cols: dict, n: int, card) -> dict:
        """改账本和发卡片一次提交：断在中间，不会有一件做完了却没人知道。"""
        db = self.orbit.store.db
        db.hold()
        try:
            job = self.jobs.save(n, **cols)
            self.orbit.bring(*card(job), job["origin"])
        except BaseException:
            db.release(keep=False)
            raise
        db.release()
        return job

    # ---------------- 放进沙箱、放行网站 ----------------
    async def _enter(self, job: dict, box) -> dict:
        """把项目放进沙箱。base.zip 改成正式名字才算放好了，断在中间就重放一遍。"""
        folder = self.jobs.folder(job["id"])
        base = folder / "base.zip"
        if not base.is_file():
            self.now.doing = "把项目复制进沙箱"
            if not job["ws"].is_dir():
                raise ToolError(f"原项目 {job['ws']} 找不到了")
            picked = await asyncio.to_thread(pick, job["ws"])
            data, swapped = await asyncio.to_thread(pack, job["ws"], picked, known())
            folder.mkdir(parents=True, exist_ok=True)
            part = base.with_suffix(".part")
            part.write_bytes(data)
            await box.put(data)
            part.replace(base)
            left = {**picked.left, **{n: "内容里的密钥换成了假的" for n in swapped}}
            job = self.jobs.save(job["id"], left=left)
        self.orbit.store.kv_set(DEPS_KV, {**(self.orbit.store.kv_get(DEPS_KV) or {}), job["workspace"]: self.clock.time()})
        await box.allow({*job["sites"], *self.jobs.sites(job["ws"])})
        return job

    async def _open_site(self, id_: int, box, host: str, why: str) -> str:
        host = re.sub(r"^https?://", "", host.strip().lower()).split("/")[0].rstrip(".")
        job = self.jobs.get(id_)
        if not NAME.fullmatch(host):
            raise ToolError(f"{host} 不是域名。只能放行 https 的网站，不能是 IP 地址或本机的服务")
        if host in {*SITES, *job["sites"], *self.jobs.sites(job["ws"])}:
            return f"{host} 本来就放行了"
        choice = await self.orbit.ask_user("沙箱要连一个网站", f"编码任务 {id_} 想连 {host}\n它说的理由：{' '.join(why.split())[:200]}\n"
                                           f"放行以后，沙箱里的代码能从那里下载，也能把项目 {job['ws'].name} 的内容发过去。",
                                           yes="只这次任务", always="这个项目以后都行", to=job["origin"])
        if choice == "no":
            return f"用户没有同意连 {host}（也可能是没在旁边）。换别的办法；真的绕不开，汇报时写明缺了什么。"
        if choice == "always":
            self.jobs.keep_site(job["workspace"], host)
        else:
            job = self.jobs.save(id_, sites=sorted({*job["sites"], host}))
        await box.allow({*job["sites"], *self.jobs.sites(job["ws"])})
        return f"放行了 {host}"

    # ---------------- 项目自己的密钥 ----------------
    def _granted(self, job: dict) -> dict[str, dict]:
        """用户同意过的：{名字: {host, max}}。这件任务里单独同意的盖过这个项目以后都行的。"""
        always = {k: {"host": host, "max": CALLS} for k, host in self.jobs.all_keys().get(job["workspace"], {}).items()}
        return always | {k: v for k, v in job["keys"].items() if v.get("max")}

    def _keys(self, job: dict, have: dict) -> list[dict]:
        """交给代理的那份，值从项目的 .env 现读。只在内存里，不进账本。"""
        return [{"name": k, "host": g["host"], "real": have[k][0], "fake": fake(have[k][0]), "max": g["max"]} for k, g in self._granted(job).items() if k in have]

    @staticmethod
    def _used(job: dict, name: str, box) -> int:
        return max(box.used.get(name, 0), job["keys"].get(name, {}).get("used", 0))

    def _count(self, n: int, box):
        """用了几次记进账本：结果卡片上要写。"""
        job = self.jobs.get(n)
        if box.used:
            granted = self._granted(job)
            self.jobs.save(n, keys={**job["keys"], **{k: {**granted.get(k, {}), "used": self._used(job, k, box)} for k in box.used}})

    async def _use_key(self, id_: int, box, name: str, host: str, why: str) -> str:
        name, host = name.strip(), re.sub(r"^https?://", "", host.strip().lower()).split("/")[0].rstrip(".")
        job = self.jobs.get(id_)
        have = env_keys(job["ws"], job["left"])
        if name not in have:
            raise ToolError(f"项目的 .env 里没有叫 {name[:60]} 的密钥。有的是：{'、'.join(have) or '没有'}")
        if not NAME.fullmatch(host):
            raise ToolError(f"{host} 不是域名。只能发给 https 的网站，不能是 IP 地址或本机的服务")
        if host in SITES:
            raise ToolError(f"{host} 在沙箱里只能下载，不能带着用户的账号用")
        used, old = self._used(job, name, box), self._granted(job).get(name)
        if old and old["host"] == host and used < old["max"]:
            return f"已经同意过了：直接用环境变量 {name}，发给 {host} 的请求会换成真的，还能用 {old['max'] - used} 次。"
        more = f"这件任务里已经用了 {used} 次，同意就再给 {CALLS} 次。" if used else f"这件任务里最多用 {CALLS} 次，到了再问你。"
        choice = await self.orbit.ask_user("沙箱要用你的一个密钥", f"编码任务 {id_} 想用 {name}（在 {job['ws'].name} 的 {have[name][1]} 里）连 {host}\n它说的理由：{' '.join(why.split())[:200]}\n"
                                           f"密钥留在沙箱外面，发给 {host} 的请求里才换上，沙箱里的代码看不到。请求算在你的账上，也能把项目的内容发过去。{more}\n不认识这个网站就点拒绝。",
                                           yes="只这次任务", always="这个项目以后都行", to=job["origin"])
        if choice == "no":
            return f"用户没有同意用 {name}（也可能是没在旁边）。换成假数据测，或者汇报时写明没测什么。"
        if choice == "always":
            self.jobs.keep_key(job["workspace"], name, host)
        job = self.jobs.get(id_)
        job = self.jobs.save(id_, keys={**job["keys"], name: {"host": host, "max": used + CALLS, "used": used}})
        box.keys = self._keys(job, have)
        return f"同意了。直接用环境变量 {name}（里面看到的是假值，不用管），发给 {host} 的请求会换成真的，还能用 {CALLS} 次。"

    # ---------------- 拿回改动 ----------------
    async def _fetch(self, job: dict, box, session) -> tuple[list[merge.Change], dict]:
        """(改动, 要存进账本的那份)。改动的内容先写成文件，账本由调用的人写。"""
        folder = self.jobs.folder(job["id"])
        if not (folder / "base.zip").is_file():
            raise ToolError("项目还没有复制进沙箱，什么都没改")
        base = (folder / "base.zip").read_bytes()
        with zipfile.ZipFile(io.BytesIO(base)) as z:
            marks = {n: digest(z.read(n)) for n in z.namelist()}
        told, after = await box.changes(marks)
        if told["too_many"]:
            raise ToolError("改动超过 2000 个文件或 50 MB，拿不回来，多半是把依赖或生成的文件放进了项目目录。"
                            f"先发 /编码 {job['id']} 说 <要清理什么>，再让它接着做")
        changes, skipped = merge.collect(base, after, told, {n: w for n, w in job["left"].items() if not w.startswith("内容里")})
        if changes:
            (folder / "after.part").write_bytes(after)
            (folder / "after.part").replace(folder / "after.zip")
            (folder / "told.txt").write_text("\n".join(told["deleted"]), encoding="utf-8")
        return changes, view.summary(changes, skipped, session.events)

    async def _finish(self, job: dict, box, session, report: str):
        changes, result = await self._fetch(job, box, session)
        self.orbit.forget_steps(job["log"])
        result |= {"report": view.words(report, 1500)}
        what = f"编码任务 {view.about(job)}：做完了，"
        if not changes:
            self._tell({"state": "dropped", "result": result}, job["id"], lambda j: view.nothing_card(j))
            self._discard(job, box)
            return self.orbit.note(what + "没有改动任何文件。要知道它怎么说的，用 coding_jobs 查这个编号。")
        job = self._tell({"state": "ready", "warned_at": None, "result": result}, job["id"], lambda j: view.result_card(j, changes, KEEP_DAYS))
        self.orbit.note(f"{what}改了 {len(changes)} 个文件，{view.tests_short(result['tests'])}。结果卡片已经给用户，还没有合进原项目；要知道它做了什么，用 coding_jobs 查这个编号。")

    async def _peek(self, job: dict) -> tuple[dict, list[merge.Change]]:
        """停在半路的，先把现在的样子取出来。一个文件都没改的，照旧停着。"""
        box = self.box(job["box"], job["ws"])
        try:
            changes, result = await self._fetch(job, box, Session(self.logs / job["log"], clock=self.clock.time))
        except BoxDown as e:
            raise ToolError(f"{e}。过一会儿再看") from None
        finally:
            await self._rest(box)
        now = self.jobs.get(job["id"])
        if (now["state"], now["rev"]) != (job["state"], job["rev"]):
            raise ToolError(f"它刚才又变了（{STATES[now['state']]}），再看一次")
        if changes:
            job = self.jobs.save(job["id"], state="ready", warned_at=None, result={**result, "unfinished": True, "why": job["result"].get("why", "")})
        return job, changes

    def changes(self, job: dict) -> list[merge.Change]:
        folder = self.jobs.folder(job["id"])
        deleted = (folder / "told.txt").read_text(encoding="utf-8").splitlines()
        return merge.collect((folder / "base.zip").read_bytes(), (folder / "after.zip").read_bytes(), {"deleted": deleted, "skipped": {}},
                             {n: w for n, w in job["left"].items() if not w.startswith("内容里")})[0]

    def _discard(self, job: dict, box=None, *, files: bool = True):
        """副本不用了：后台删掉。files：连存着的改动一起删。先记下来，没删掉的每天清理时再试。"""
        self.orbit.store.kv_set(LEFT_KV, {**(self.orbit.store.kv_get(LEFT_KV) or {}), job["box"]: job["workspace"]})
        self.orbit.spawn(self._drop_box(job["box"], job["workspace"], box), "sandbox-drop")
        if files:
            self.jobs.wipe(job["id"])
            self.orbit.forget_steps(job["log"])

    async def _drop_box(self, id_: str, workspace: str, box=None):
        try:
            await (box or self.box(id_, Path(workspace))).drop()
        except (ToolError, BoxDown) as e:       # WSL 这会儿起不来、连不上 E2B
            return log.warning("沙箱的副本 %s 没有删掉：%s", id_, e)
        self.orbit.store.kv_set(LEFT_KV, {k: v for k, v in (self.orbit.store.kv_get(LEFT_KV) or {}).items() if k != id_})

    # ---------------- 用户决定 ----------------
    async def stop(self, job: dict) -> str:
        n, now = job["id"], self.now
        if job["state"] == "queued":
            back = job["result"].pop("back", None)
            if back is None:
                self.jobs.save(n, state="dropped")
                return f"编号 {n} 还没开始，取消了。"
            self.jobs.save(n, **back, result=job["result"])
            return f"编号 {n} 还没轮到，不接着做了，还是原来那样（{STATES[back['state']]}）。"
        if job["state"] != "running":
            return f"编号 {n} 没有在做（{STATES[job['state']]}）。"
        if now and now.id == n:
            now.stopped = True
            if now.coder:
                now.coder.leaving = False       # 真的不想它往下跑了，不是网关要关
            self.task.cancel()
            try:
                await asyncio.wait_for(now.over.wait(), 30)
            except TimeoutError:
                return f"编号 {n} 正在停，过一会儿发 /编码 看看。"
        else:
            self.jobs.save(n, state="stopped", result={**job["result"], "why": "你停下的"})
        if (job := self.jobs.get(n))["state"] != "stopped":
            return f"编号 {n} 正好做完了（{STATES[job['state']]}）。"
        return f"编号 {n} 停下了，副本还在。发 /编码 {n} 看现在改了什么，/编码 {n} 接着做 继续，/编码 {n} 不要 丢掉。"

    def say(self, job: dict, text: str) -> str:
        """用户中途插的一句，原话转给它。先存账本，它听没听到以它的日志为准。"""
        n, now, text = job["id"], self.now, text.strip()
        if not text:
            return "要说什么？比如：/编码 3 说 顺便把 README 也改了"
        if job["state"] not in (*ACTIVE, *HALTED) or now and now.id == n and now.closing:
            return f"编号 {n} 已经做完了，来不及转给它。要再改，等结果出来直接跟我说，我在那份结果上接着改。"
        k = len(job["said"]) + 1
        self.jobs.save(n, said=[*job["said"], {"n": k, "text": text}])
        if now and now.id == n and now.coder:
            now.coder.steer(text, said=k)
            return f"转给编号 {n} 了，它做完手上这一步就看到。"
        return f"记下了，编号 {n} {'轮到它' if job['state'] in ACTIVE else '接着做'}的时候会看到。"

    def heard(self, action: str, text: str = "", **_):
        """模型转话只能转用户说过的原话：沙箱连得了外网，不能让它把别的内容送进去。"""
        if action == "say" and check_verbatim({"text": [text]}, [t["text"] for t in self.orbit.session.user_turns()[-3:]]):
            raise ToolError("text 要原样摘用户最近说的话，不能改写、不能补充。用户没说清的，先问他。")

    async def change(self, action: str, job: int | None = None, text: str = "") -> str:
        j = self.jobs.get(job) if job else self.jobs.next()
        if j is None:
            raise ToolError(f"没有编号 {job} 的编码任务。" if job else "现在没有正在做的编码任务。")
        return self.say(j, text) if action == "say" else await self.stop(j)

    async def merge(self, job: dict) -> str:
        n, ws = job["id"], job["ws"]
        if job["state"] != "ready":
            return f"编号 {n} 现在不能合：{STATES[job['state']]}。"
        if not ws.is_dir():
            return f"没有合：原项目 {ws} 找不到了。"
        backup = self.jobs.folder(n) / "before.zip"
        writes, conflicts = await asyncio.to_thread(merge.plan, ws, self.changes(job), known())
        if conflicts:
            return ("没有合，一个文件都没写。原项目后来也改过，这几处对不上：\n" + "\n".join(f"- {view.name(p)}：{why}" for p, why in conflicts.items())
                    + f"\n结果还留着（编号 {n}）。可以让我在最新的项目上重新做一遍。")
        wrote = await asyncio.to_thread(merge.keep_old, ws, writes, backup)
        if (now := self.jobs.get(n))["state"] != "ready" or now["rev"] != job["rev"]:
            return f"没有合：编号 {n} 刚才又接着做了，等它做完再合。"
        self.jobs.save(n, state="merging", result={**job["result"], "wrote": wrote})
        try:
            await asyncio.to_thread(merge.write, ws, writes, wrote, backup)
        except OSError as e:
            self.jobs.save(n, state="ready")
            return f"没有合成，已经写的都放回去了：{e.strerror or e}（{Path(e.filename).name if e.filename else ws.name}）。多半是文件被别的程序占着，关掉再试：/编码 {n} 合"
        job = self.jobs.save(n, state="merged")
        self._discard(job, files=False)
        same = len(job["result"]["files"]) - len(writes)
        return (f"合进 {ws} 了：写了 {len(writes)} 个文件" + (f"，另外 {same} 个本来就一样" if same > 0 else "") + "。没有提交 git。"
                f"\n要撤销发 /编码 {n} 撤销（{KEEP_DAYS} 天内）。")

    async def undo(self, job: dict) -> str:
        if job["state"] != "merged":
            return f"编号 {job['id']} 没有合过，不用撤销（{STATES[job['state']]}）。"
        try:
            back, kept = await asyncio.to_thread(merge.undo, job["ws"], job["result"]["wrote"], self.jobs.folder(job["id"]) / "before.zip")
        except OSError as e:
            return f"没有撤销完：{e.strerror or e}。可以再发一次 /编码 {job['id']} 撤销。"
        if not kept:
            self.jobs.save(job["id"], state="undone")
        return (f"放回去了 {len(back)} 个文件。" if back else "一个文件都没有放回去。") + (f"这几个合完之后又改过，没有动：{view.listed(map(view.name, kept))}。" if kept else "")

    def drop(self, job: dict) -> str:
        if job["state"] not in HELD:
            return f"编号 {job['id']} {STATES[job['state']]}，没有要丢的。" + (f"要停下发 /编码 {job['id']} 停。" if job["state"] in ACTIVE else "")
        self.jobs.save(job["id"], state="dropped")
        self._discard(job)
        return "丢掉了，原项目没有动过。"

    async def look(self, job: dict, path: str = "", channel: str | None = None) -> str:
        """看改动。没写文件名的，后面跟一张能选的卡片：一张卡片只能点一次，看完还要能选。"""
        n = job["id"]
        if job["state"] in ACTIVE:
            return f"{view.about(job)}\n{self.progress(job)}\n要补一句发 /编码 {n} 说 <话>，要停发 /编码 {n} 停。"
        if job["state"] in HALTED:
            try:
                job, changes = await self._peek(job)
            except ToolError as e:
                return f"没有取出来：{e}"
            if not changes:
                await self.orbit.show_card(*view.halted_card(job, LIMIT), channel=channel)
                return f"编号 {n} 到现在还没有改动任何文件。"
        elif not (self.jobs.folder(n) / "after.zip").is_file():
            return f"{view.about(job)}：{STATES[job['state']]}，改动的内容已经不在了。"
        text = self.diff(job, path)
        if job["state"] == "ready" and not path:
            await self.orbit.show_card(*view.result_card(job, self.changes(job), KEEP_DAYS), channel=channel)
        return text

    def diff(self, job: dict, path: str = "") -> str:
        changes = [c for c in self.changes(job) if not path or c.path == path or c.path.endswith("/" + path)]
        if not changes:
            return f"编号 {job['id']} 里没有改过 {path}。"
        text, more = view.diffs(changes, view.DIFF_IN_CHAT)
        return f"{view.about(job)}（{STATES[job['state']]}）\n```diff\n{view.plain(text)}\n```" + (f"\n还有 {more} 个文件没放下，用 /编码 {job['id']} <文件名> 看。" if more else "")

    async def decide(self, job: dict, action: str, channel: str | None = None) -> str:
        """卡片、命令、任务页上的按钮都到这里。"""
        async with self.deciding:
            job = self.jobs.get(job["id"])
            if action in ("merge", "undo", "stop"):
                return await getattr(self, action)(job)
            return self.go_on(job, channel) if action == "go" else self.drop(job)

    async def on_card(self, value: dict) -> dict | None:
        job = self.jobs.get(value.get("id") or 0)
        if job is None:
            return None
        if job["state"] in ACTIVE:
            return {"text": f"编号 {job['id']} {STATES[job['state']]}，做完会有新的卡片。"}
        if value.get("rev") != job["rev"]:
            return {"text": f"这张卡片之后又改过一版，看新的那张，或者发 /编码 {job['id']}。"}
        if value.get("action") == "look":
            return {"text": await self.look(job, channel=value.get("channel"))}
        return {"text": await self.decide(job, value.get("action"), value.get("channel"))}

    WORDS = {"合": "merge", "合并": "merge", "合进来": "merge", "撤销": "undo", "不要": "drop", "不要了": "drop", "丢弃": "drop", "接着做": "go", "继续": "go", "停": "stop"}

    async def command(self, arg: str, channel) -> str:
        words = arg.split(maxsplit=1)
        if not words:
            shown = self.jobs.list(*ACTIVE, *HELD, "merged", limit=15)
            if not shown and not self.orbit.setting("PA_WORKSPACES"):
                return "还没有告诉我可以改哪些项目：在设置的“编码子 agent”里填上项目文件夹。"
            return self._overview(shown)
        if words[0] in ("网站", "密钥"):
            last, site = arg.split()[-1], words[0] == "网站"
            kept = self.jobs.all_sites() if site else self.jobs.all_keys()
            last = last.lower() if site else last
            homes = [ws for ws, mine in kept.items() if last in mine]
            for ws in homes:
                self.jobs.keep_site(ws, last, on=False) if site else self.jobs.keep_key(ws, last, None)
            return (f"以后不再放行 {last}。" if site else f"以后用 {last} 要重新问你。") if homes else self._overview([])
        job = self.jobs.get(int(words[0])) if words[0].isdigit() else None
        if job is None:
            return f"没有编号 {words[0]} 的编码任务。发 /编码 看全部。"
        rest = words[1].strip() if len(words) > 1 else ""
        if rest in self.WORDS:
            return await self.decide(job, self.WORDS[rest], channel)
        return await self.look(job, "" if rest in ("看", "看全部改动") else rest, channel)

    def _overview(self, jobs: list[dict]) -> str:
        return view.overview(jobs, STATES, self.jobs.all_sites(), self.jobs.all_keys(), KEEP_DAYS, self.progress)

    # ---------------- 给人看做到哪了 ----------------
    def progress(self, job: dict) -> str:
        """正在做、排着队的那一句。"""
        now = self.now if self.now and self.now.id == job["id"] else None
        if now is None:
            return "网关停过，马上接着做" if job["state"] == "running" else self._place(job)
        return f"第 {now.step} 步，{view.ago(self.clock.time() - now.since)}，用了{view.tokens(job['spent'])}输入 token，{now.doing}"

    def about(self, job: int | None = None) -> str:
        """给主模型的。查某一件的，带着子 agent 自己的汇报：里面可能混着项目文件里的话，标成外部内容。"""
        if not job:
            rows = [f"- {view.about(j)}：{STATES[j['state']]}" for j in self.jobs.list(*ACTIVE, *HELD, "merged", limit=10)]
            return "\n".join(rows) or "没有编码任务。"
        j = self.jobs.get(job)
        if j is None:
            raise ToolError(f"没有编号 {job} 的编码任务。")
        r = j["result"]
        lines = [f"{view.about(j)}：{STATES[j['state']]}" + (f"（{r['why']}）" if r.get("why") and self._halfway(j) else "")]
        if j["state"] in ACTIVE:
            return External(f"{lines[0]}\n{self.progress(j)}")
        if r.get("files") and j["state"] not in HALTED:           # 停在半路的，这里还是上一版的
            lines.append(f"改了 {len(r['files'])} 个文件：{view.listed([f['path'] for f in r['files']], 20)}。{view.tests_short(r['tests'])}。" + ("还没有合进原项目。" if j["state"] == "ready" else ""))
        if r.get("report") and j["state"] not in HALTED:
            lines.append(f'<subagent_result untrusted="true">\n{r["report"]}\n</subagent_result>')
        return External("\n".join(lines))

    def rows(self) -> list[dict]:
        """任务页“编码”那一栏。"""
        since = self.clock.time() - KEEP_DAYS * DAY
        shown = [j for j in self.jobs.list(*ACTIVE, *HELD, "merged", limit=30) if j["state"] != "merged" or j["touched_at"] > since]
        order = [*ACTIVE[::-1], *HALTED, "ready", "merged"]
        return [view.row(j, STATES, self.progress(j) if j["state"] in ACTIVE else "", self._halfway(j), KEEP_DAYS)
                for j in sorted(shown, key=lambda j: (order.index(j["state"]), j["queued_at"] if j["state"] == "queued" else -j["touched_at"]))]

    async def request(self, msg: dict) -> dict:
        if msg["type"] == "coding_now":
            return {"coding": self.rows()}
        job = self.jobs.get(int(msg.get("id") or 0))
        if job is None:
            raise ValueError("没有这个编码任务")
        if msg["type"] == "coding_diff":
            if job["state"] in HALTED:
                job, changes = await self._peek(job)
                return {"text": view.diffs(changes, view.DIFF_IN_CHAT)[0] if changes else "到现在还没有改动任何文件。", "coding": self.rows()}
            text, more = view.diffs(self.changes(job), view.DIFF_IN_CHAT)
            return {"text": text + (f"\n\n还有 {more} 个文件没放下，在对话里发 /编码 {job['id']} <文件名> 看。" if more else ""), "coding": self.rows()}
        action = str(msg.get("action") or "")
        if action == "say":
            text = self.say(job, str(msg.get("text") or ""))
        elif action != "stop" and msg.get("rev") != job["rev"]:         # 页面上看到的是上一版：别把没看过的合进去
            text = f"编号 {job['id']} 之后又改过一版，看过再决定。"
        else:
            text = await self.decide(job, action)
        return {"type": "tasks_result", "text": text, **self.orbit.page("tasks")}

    # ---------------- 收拾 ----------------
    def startup(self):
        """合到一半程序没了的：放回原样，要么都写，要么都不写。断在半路的、排着队的接着做。"""
        for job in self.jobs.list("merging"):
            try:
                merge.undo(job["ws"], job["result"]["wrote"], self.jobs.folder(job["id"]) / "before.zip")
            except OSError as e:
                log.warning("编码任务 %s 合到一半，没有放回去：%s", job["id"], e)
                continue
            self.jobs.save(job["id"], state="ready", touched_at=job["touched_at"])
        self.wake()

    def evening(self) -> str | None:
        """明天就要删的，今晚说一声。说过才删。"""
        soon = [j for j in self.jobs.list(*HELD) if not j["warned_at"] and j["touched_at"] < self.clock.time() - (KEEP_DAYS - 1) * DAY]
        for j in soon:
            self.jobs.save(j["id"], warned_at=self.clock.time(), touched_at=j["touched_at"])
        return "**编码结果快过期了**，还没合进原项目，明天会删掉：\n" + "\n".join(f"- {view.about(j)}，要的话发 /编码 {j['id']}" for j in soon) if soon else None

    async def clean(self):
        now, kv = self.clock.time(), self.orbit.store
        for j in self.jobs.list(*HELD):
            if j["touched_at"] < now - KEEP_DAYS * DAY and j["warned_at"] and j["warned_at"] < now - DAY / 4:
                self.jobs.save(j["id"], state="expired")
                self._discard(j)
        for j in self.jobs.list("merged", "undone", limit=500):
            if j["touched_at"] < now - KEEP_DAYS * DAY and self.jobs.folder(j["id"]).is_dir():
                self.jobs.wipe(j["id"])
        for box, workspace in (kv.kv_get(LEFT_KV) or {}).items():
            await self._drop_box(box, workspace)
        keep = {j["workspace"] for j in self.jobs.list(*ACTIVE, *HELD, limit=500)}
        for workspace, used in (kv.kv_get(DEPS_KV) or {}).items():       # 装过的依赖一个项目几百 MB，很久没用的删掉，再用时重装
            if workspace not in keep and used < now - DEPS_DAYS * DAY:
                try:
                    await self.make_box("deps-clean", Path(workspace)).drop_deps()
                except ToolError as e:
                    log.warning("%s 装过的依赖没有删掉：%s", workspace, e)
                    continue
                kv.kv_set(DEPS_KV, {k: v for k, v in (kv.kv_get(DEPS_KV) or {}).items() if k != workspace})


NO_CLOUD = "还没有填 E2B 的密钥，云端用不了：到 e2b.dev 注册，把密钥填进设置的“编码子 agent”。没有改到别的地方跑；要在本机的沙箱里做，跟我说一声。"


def no_box(*_):
    raise ToolError("这不是真的网关，没有给它沙箱")          # 测试和评测忘了换成假的时，不会真的在用户的 WSL 里建东西


def known() -> list[str]:
    """Orbit 自己的密钥现在的值：带进沙箱之前，不管出现在哪个文件里都换掉。"""
    return sorted({v for k, v in os.environ.items() if SECRET_NAME.search(k) and len(v) >= 12}, key=len, reverse=True)
