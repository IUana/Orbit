"""调度器：cron 任务和 heartbeat 用同一套机制（OpenClaw 2026.8 之后也把 heartbeat 并进了普通的自动化任务）。

- 任务存在 cron.json，重启不丢。调度跑在 Gateway 进程里，不在模型里。
- 四种时间：daily（每天 HH:MM）、weekly（每周几 HH:MM）、every（每 N 分钟）、once（一次性）。
- 监控类任务的两个策略：active_hours 限定执行窗口（安静时段不跑）；idle_only 主会话正忙时让路。
- 重启后错过的周期任务不补跑，直接排到下一次；一次性任务错过不超过 24 小时就立即补跑。
  （OpenClaw 的做法更稳：重启时把逾期任务重新排期，而不是在启动瞬间集中执行。）
- builtin 任务（heartbeat、每晚维护）每次启动由 Gateway 注册，不写进 cron.json。
- 时间基准是**调度时区**（PA_SCHED_TZ，默认 Asia/Shanghai），不是系统本地时区：
  at=HH:MM、days=、once 的 at=YYYY-MM-DDTHH:MM 都按它解析，next_run 只是它换算出的绝对时间戳。
  这样用户把 Windows 时区设成 UTC-8 也不会让 21:00 的提醒跑到 UTC+8 次日 13:00。
"""
import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, tzinfo
from pathlib import Path

from .clock import describe_sched_zone, in_window, sched_zone, tz_name, tz_offset_label

log = logging.getLogger("myagent.scheduler")


@dataclass
class Job:
    name: str
    prompt: str
    kind: str                         # daily | weekly | every | once
    at: str | None = None             # daily/weekly: "22:00"；once: "2026-10-26T09:00"
    days: list[int] | None = None     # weekly：0=周一 … 6=周日
    minutes: int | None = None        # every
    active_hours: list[str] | None = None   # ["08:00", "23:00"]
    idle_only: bool = False
    scratch: str | None = None        # 检查清单文件，比如 HEARTBEAT.md；内容会拼进 prompt
    handler: str = "agent"            # agent：起一个隔离会话跑模型；maintenance：记忆维护，不调对话模型
    builtin: bool = False
    quiet: bool = False               # 悄悄跑、用户不用等它：状态栏的“下一项”不算它
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    next_run: float | None = None
    last_result: str = ""             # 上次有意义的结果，下次运行时作为上下文，避免重复提醒同一件事


def _aware(now: datetime) -> datetime:
    """FakeClock 有时会被塞进 naive 时间：按系统本地时区补上。

    这一步只是把一个绝对时刻说清楚，不参与排期；排期永远在调度时区里做。
    """
    return now if now.tzinfo else now.astimezone()


def _hhmm(value: str | None) -> tuple[int, int]:
    try:
        hh, mm = map(int, (value or "09:00").split(":"))
    except ValueError as e:
        raise ValueError(f"at 需要 HH:MM，收到 {value!r}") from e
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError(f"at 需要合法的时间点，收到 {value!r}")
    return hh, mm


def parse_once(value: str | None, tz: tzinfo) -> datetime:
    """once 的 at=YYYY-MM-DDTHH:MM：没写 offset 就按调度时区解读（不能用 astimezone()，那会落到系统本地时区）。"""
    try:
        when = datetime.fromisoformat(value or "")
    except ValueError as e:
        raise ValueError(f"once 的 at 需要 YYYY-MM-DDTHH:MM，收到 {value!r}") from e
    return when.replace(tzinfo=tz) if when.tzinfo is None else when


def next_after(job: Job, now: datetime, tz: tzinfo | None = None) -> datetime | None:
    """下一次触发时刻（返回时区为调度时区）。now 可以来自任意时区的 clock。"""
    tz = tz or sched_zone()
    now = _aware(now)
    if job.kind == "every":
        return now + timedelta(minutes=job.minutes or 60)
    if job.kind == "once":
        return None
    hh, mm = _hhmm(job.at)
    local = now.astimezone(tz)
    cand = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    for _ in range(8):
        # 用 aware datetime 逐日 +1 天是“墙钟”运算：换时区（含 DST）后仍是同一个本地 HH:MM
        if cand > now and (job.kind == "daily" or cand.weekday() in (job.days or [])):
            return cand
        cand += timedelta(days=1)
    return None


def first_run(job: Job, now: datetime, tz: tzinfo | None = None) -> float | None:
    """任务的首次/重新排期时间戳。restart 时也走这里，所以 cron.json 里旧的 next_run 不会造成整体偏移。"""
    tz = tz or sched_zone()
    now = _aware(now)
    if job.kind == "once":
        when = parse_once(job.at, tz)
        return when.timestamp() if now - when < timedelta(hours=24) else None
    nxt = next_after(job, now, tz)
    return nxt.timestamp() if nxt else None


class Scheduler:
    def __init__(self, path: Path, clock, on_due, *, is_busy=lambda: False, tz: tzinfo | None = None):
        self.path, self.clock, self.on_due, self.is_busy = path, clock, on_due, is_busy
        self.tz = tz or sched_zone()                         # 调度时间基准：PA_SCHED_TZ，默认 Asia/Shanghai
        log.info(describe_sched_zone(self.tz))               # 启动就落一行，排查提醒时间先看它
        self.jobs: dict[str, Job] = {}
        if path.exists():
            for d in json.loads(path.read_text(encoding="utf-8")):
                job = Job(**d)
                job.next_run = first_run(job, clock.now(), self.tz)   # 重启：重新排期，不补跑周期任务
                if job.next_run is not None:                 # 错过太久的一次性任务直接丢弃
                    self.jobs[job.id] = job

    def save(self):
        data = [asdict(j) for j in self.jobs.values() if not j.builtin]
        tmp = self.path.with_suffix(".tmp")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)   # 先写临时文件再替换：中途崩溃不会留下半个 JSON

    def add(self, job: Job) -> Job:
        if job.kind not in ("daily", "weekly", "every", "once"):
            raise ValueError("kind 只能是 daily / weekly / every / once")
        job.next_run = first_run(job, self.clock.now(), self.tz)
        if job.next_run is None:
            raise ValueError("算不出下一次运行时间：检查 at / days / minutes")
        self.jobs[job.id] = job
        self.save()
        return job

    def remove(self, job_id: str) -> bool:
        job = self.jobs.pop(job_id, None)
        self.save()
        return job is not None

    def describe(self) -> str:
        if not self.jobs:
            return "没有定时任务。"
        # 时间一律按调度时区显示：用户看到的“下次 21:00”就是调度器理解的 21:00
        lines = [f"调度时区 {tz_name(self.tz)} ({tz_offset_label(self.tz)})，下面的“下次”都按它显示"]
        for j in self.jobs.values():
            when = datetime.fromtimestamp(j.next_run, self.tz).strftime("%m-%d %H:%M") if j.next_run else "—"
            lines.append(f"- {j.id} {j.name}（{j.kind} {j.at or ''}{j.minutes or ''}）下次 {when}"
                         + ("  [内置]" if j.builtin else ""))
        return "\n".join(lines)

    async def tick(self) -> list[Job]:
        """检查一遍到点的任务。由 run_forever 每 30 秒调用一次；测试里直接调用。"""
        now = self.clock.now()
        fired = []
        for job in list(self.jobs.values()):
            if not job.enabled or job.next_run is None or job.next_run > now.timestamp():
                continue
            # 安静时段是用户眼里的墙钟时间（UTC+8），不能拿本机墙钟比
            if job.active_hours and not in_window(now.astimezone(self.tz), *job.active_hours):
                job.next_run = (now + timedelta(minutes=10)).timestamp()   # 窗口外：稍后再看
                continue
            if job.idle_only and self.is_busy():
                job.next_run = (now + timedelta(minutes=2)).timestamp()    # 主会话正忙：让路
                continue
            nxt = next_after(job, now, self.tz)
            if nxt is None:
                self.jobs.pop(job.id, None)          # 一次性任务：执行后删除
            else:
                job.next_run = nxt.timestamp()
            fired.append(job)
            await self.on_due(job)
        if fired:
            self.save()
        return fired

    async def run_forever(self, interval=30):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            await self.clock.sleep(interval)