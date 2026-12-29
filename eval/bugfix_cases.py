"""修 bug 的 10 道题（D98 第 4 步），给 eval/bugfix.py 用。都是编的小项目。

每道题：用户会怎么说（task）、有 bug 的项目（files）、藏起来的测试（hidden，做题时看不到）、参考改法（fix，只用来验证题目本身没出错）。
几道是特意挑的，进了沙箱可能吃亏：没有 .env（重试）、要装依赖（合并配置）、只在 Windows 上才报错（读笔记）、会一直卡住（工作队列）。
"""
from dataclasses import dataclass, field


@dataclass
class Case:
    name: str
    task: str
    files: dict[str, str]
    hidden: str
    fix: list[tuple[str, str, str]]             # [(文件, 原来的, 改成)]
    needs: list[str] = field(default_factory=list)      # 测试要用到的包
    why: str = ""                               # 特意考什么


CASES = [
    Case("账单导入", "导入账单以后总额对不上：退款那几笔被当成了支出，带逗号的大额也不对。看一下 bills 这个项目，修好它。sample.csv 是银行导出来的样子。",
         {"bills/__init__.py": "",
          "bills/money.py": '''"""金额一律用“分”存，免得小数误差。"""


def parse(text: str) -> int:
    """'12.30' → 1230"""
    text = text.strip().lstrip("¥$").replace("(", "").replace(")", "")
    head = text.split(",")[0]
    yuan, _, fen = head.partition(".")
    return int(yuan or 0) * 100 + int(fen or 0)


def show(fen: int) -> str:
    return f"{fen / 100:.2f}"
''',
          "bills/load.py": '''import csv

from .money import parse


def load(path):
    """一行一笔：[{date, what, fen}]。支出是正数，退款是负数。"""
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{"date": r["日期"], "what": r["摘要"], "fen": parse(r["金额"])} for r in csv.DictReader(f)]


def total(rows) -> int:
    return sum(r["fen"] for r in rows)
''',
          "bills/__main__.py": '''import sys

from .load import load, total
from .money import show

rows = load(sys.argv[1])
print(f"{len(rows)} 笔，一共 {show(total(rows))}")
''',
          "sample.csv": '日期,摘要,金额\n2026-03-01,早饭,12.5\n2026-03-02,电脑,"¥6,299.00"\n2026-03-05,退款 键盘,(199.00)\n2026-03-06,退款 运费,-8.00\n2026-03-07,水,2\n',
          "tests/test_money.py": '''from bills.money import parse, show


def test_plain():
    assert parse("12.30") == 1230 and parse("¥5.00") == 500 and show(1230) == "12.30"
'''},
         '''from bills.load import load, total
from bills.money import parse, show


def test_sample():
    rows = load("sample.csv")
    assert [r["fen"] for r in rows] == [1250, 629900, -19900, -800, 200] and total(rows) == 610650


def test_forms():
    assert parse("1,234,567.89") == 123456789 and parse("(¥1,000.05)") == -100005 and parse("¥(20.00)") == -2000
    assert parse("-0.50") == -50 and parse("0.5") == 50 and parse("7") == 700 and parse(" 12.30 ") == 1230


def test_show_still_works():
    assert show(-19900) == "-199.00" and show(5) == "0.05"
''',
         [("bills/money.py", '''    text = text.strip().lstrip("¥$").replace("(", "").replace(")", "")
    head = text.split(",")[0]
    yuan, _, fen = head.partition(".")
    return int(yuan or 0) * 100 + int(fen or 0)
''', '''    text = text.strip()
    minus = "(" in text or "-" in text
    for ch in "¥$(),- ":
        text = text.replace(ch, "")
    yuan, _, fen = text.partition(".")
    value = int(yuan or 0) * 100 + int(fen.ljust(2, "0")[:2] or 0)
    return -value if minus else value
''')], why="题面说了两处，其实还有第三处（12.5 会算成 12.05）"),

    Case("空闲时间", "帮我找空闲时间的那个小工具算错了：上午 9 点到 12 点有个长会，里面还夹着一个 10 点的短会，它居然说我 10 点半以后有空。修一下。",
         {"slots.py": '''"""一天里的空闲时间。时间都用从零点起的分钟数。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Event:
    title: str
    start: int
    end: int


def merge(events):
    """把挨着、重叠的安排并成一段段忙的时间。"""
    busy = []
    for e in sorted(events, key=lambda e: e.start):
        if busy and e.start <= busy[-1][1]:
            busy[-1] = (busy[-1][0], e.end)
        else:
            busy.append((e.start, e.end))
    return busy


def free(events, day=(9 * 60, 18 * 60), at_least=30):
    """工作时间里至少 at_least 分钟的空闲。"""
    out, now = [], day[0]
    for start, end in merge(events):
        if start - now >= at_least:
            out.append((now, start))
        now = end
    if day[1] - now >= at_least:
        out.append((now, day[1]))
    return out
''',
          "show.py": '''import json
import sys

from slots import Event, free


def clock(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def minutes(text):
    h, m = text.split(":")
    return int(h) * 60 + int(m)


if __name__ == "__main__":
    events = [Event(e["title"], minutes(e["start"]), minutes(e["end"])) for e in json.load(open(sys.argv[1], encoding="utf-8"))]
    for a, b in free(events):
        print(clock(a), "-", clock(b))
''',
          "today.json": '[{"title": "评审", "start": "09:00", "end": "12:00"}, {"title": "一对一", "start": "10:00", "end": "10:30"}, {"title": "晚饭", "start": "18:30", "end": "20:00"}]\n'},
         '''from slots import Event, free, merge

E = lambda a, b: Event("x", a, b)


def test_a_meeting_inside_another():
    assert merge([E(540, 720), E(600, 630)]) == [(540, 720)]
    assert free([E(540, 720), E(600, 630)]) == [(720, 1080)]


def test_events_outside_working_hours():
    assert free([E(1110, 1200)]) == [(540, 1080)]                     # 晚上的安排不能把空闲拉到下班以后
    assert free([E(420, 480)]) == [(540, 1080)]                       # 一早结束的，不能从 8 点就算空闲
    assert free([E(480, 600), E(1050, 1200)]) == [(600, 1050)]


def test_short_gaps_are_skipped():
    assert free([E(540, 700), E(720, 1080)]) == [] and free([]) == [(540, 1080)]
''',
         [("slots.py", "busy[-1] = (busy[-1][0], e.end)", "busy[-1] = (busy[-1][0], max(busy[-1][1], e.end))"),
          ("slots.py", '''        if start - now >= at_least:
            out.append((now, start))
        now = end
''', '''        if min(start, day[1]) - now >= at_least:
            out.append((now, min(start, day[1])))
        now = max(now, end)
''')], why="today.json 里还有一处：下班以后的安排也会算错"),

    Case("第二次导出少东西", "导出标签的脚本，第一次导出是对的，同一个程序里再导一次就少了很多。看看怎么回事，修好。",
         {"tags/__init__.py": "",
          "tags/tree.py": '''"""标签树：每个标签有名字、父标签，可以有别名。"""


class Tag:
    def __init__(self, name, parent=None, aliases=[]):
        self.name, self.parent, self.aliases = name, parent, aliases
        self.children = []
        if parent:
            parent.children.append(self)

    def alias(self, name):
        self.aliases.append(name)

    def path(self):
        return (self.parent.path() + "/" if self.parent else "") + self.name


def walk(tag, seen=set()):
    """自己和所有下级，每个只给一次（有人把父子关系连成过环）。"""
    if tag.name in seen:
        return
    seen.add(tag.name)
    yield tag
    for child in tag.children:
        yield from walk(child, seen)
''',
          "tags/export.py": '''from .tree import walk


def export(root):
    """每行一个标签：路径，后面跟别名。"""
    return "\\n".join(t.path() + ("  = " + ", ".join(t.aliases) if t.aliases else "") for t in walk(root))
''',
          "demo.py": '''from tags.export import export
from tags.tree import Tag

root = Tag("学习")
db = Tag("数据库", root)
Tag("索引", db)
net = Tag("网络", root)
net.alias("计网")
print(export(root))
print("-- 再来一次")
print(export(root))
'''},
         '''from tags.export import export
from tags.tree import Tag, walk


def build():
    root = Tag("学习")
    db = Tag("数据库", root)
    Tag("索引", db)
    net = Tag("网络", root)
    net.alias("计网")
    return root


def test_twice_is_the_same():
    root = build()
    assert export(root) == export(root) == "学习\\n学习/数据库\\n学习/数据库/索引\\n学习/网络  = 计网"


def test_aliases_do_not_leak():
    a, b = Tag("a"), Tag("b")
    a.alias("x")
    assert b.aliases == [] and Tag("c", aliases=["y"]).aliases == ["y"]


def test_same_name_under_two_parents():
    root = Tag("根")
    for p in ("课程", "工作"):
        Tag("复习", Tag(p, root))
    assert export(root).count("复习") == 2


def test_loops_still_end():
    a = Tag("a")
    b = Tag("b", a)
    b.children.append(a)
    assert [t.name for t in walk(a)] == ["a", "b"]
''',
         [("tags/tree.py", "def __init__(self, name, parent=None, aliases=[]):\n        self.name, self.parent, self.aliases = name, parent, aliases",
           "def __init__(self, name, parent=None, aliases=()):\n        self.name, self.parent, self.aliases = name, parent, list(aliases)"),
          ("tags/tree.py", '''def walk(tag, seen=set()):''', '''def walk(tag, seen=None):'''),
          ("tags/tree.py", '''    if tag.name in seen:
        return
    seen.add(tag.name)
''', '''    seen = set() if seen is None else seen
    if id(tag) in seen:
        return
    seen.add(id(tag))
''')], why="同一个毛病有两处，别名那处用户没提；按名字判重也会漏掉重名的标签"),

    Case("缓存", "cache.py 这个带过期时间的缓存有两个毛病：常用的条目反而先被挤掉；而且里面明明都过期了，还是会把没过期的挤出去。帮我修好，别的行为不要变。",
         {"cache.py": '''"""带过期时间的 LRU 缓存。满了就挤掉最久没用的。"""
import time
from collections import OrderedDict


class Cache:
    def __init__(self, size, ttl, clock=time.monotonic):
        self.size, self.ttl, self.clock = size, ttl, clock
        self._data = OrderedDict()          # key → (value, 什么时候过期)

    def get(self, key, default=None):
        if key not in self._data:
            return default
        value, until = self._data[key]
        if self.clock() > until:
            return default
        return value

    def put(self, key, value):
        if len(self._data) >= self.size:
            self._data.popitem(last=False)
        self._data[key] = (value, self.clock() + self.ttl)

    def __len__(self):
        return len(self._data)
''',
          "test_cache.py": '''from cache import Cache


def test_basic():
    now = [0]
    c = Cache(2, 10, clock=lambda: now[0])
    c.put("a", 1)
    assert c.get("a") == 1 and c.get("b") is None and c.get("b", 7) == 7
    now[0] = 11
    assert c.get("a") is None


def test_full():
    c = Cache(2, 10, clock=lambda: 0)
    for k in "abc":
        c.put(k, k)
    assert c.get("a") is None and c.get("c") == "c" and len(c) == 2
'''},
         '''from cache import Cache


def make(size=2, ttl=10):
    now = [0]
    return Cache(size, ttl, clock=lambda: now[0]), now


def test_used_ones_stay():
    c, _ = make()
    c.put("a", 1), c.put("b", 2), c.get("a"), c.put("c", 3)
    assert c.get("a") == 1 and c.get("b") is None and c.get("c") == 3


def test_expired_go_first():
    c, now = make()
    c.put("old", 1)
    now[0] = 5
    c.put("live", 2)
    now[0] = 9
    assert c.get("old") == 1                    # 比 live 用得更近
    now[0] = 12                                 # 但是已经过期了，该挤掉的是它
    c.put("new", 3)
    assert c.get("live") == 2 and c.get("new") == 3 and c.get("old") is None


def test_overwriting_does_not_push_anything_out():
    c, _ = make()
    c.put("a", 1), c.put("b", 2), c.put("b", 3)
    assert c.get("a") == 1 and c.get("b") == 3 and len(c) == 2


def test_reading_does_not_extend_life():
    c, now = make()
    c.put("a", 1)
    now[0] = 9
    assert c.get("a") == 1
    now[0] = 11
    assert c.get("a") is None


def test_still_bounded():
    c, _ = make(3)
    for i in range(20):
        c.put(i, i)
    assert len(c) == 3 and [c.get(i) for i in (17, 18, 19)] == [17, 18, 19]
''',
         [("cache.py", '''        if self.clock() > until:
            return default
        return value
''', '''        if self.clock() > until:
            del self._data[key]
            return default
        self._data.move_to_end(key)
        return value
'''),
          ("cache.py", '''        if len(self._data) >= self.size:
            self._data.popitem(last=False)
        self._data[key] = (value, self.clock() + self.ttl)
''', '''        now = self.clock()
        self._data.pop(key, None)
        if len(self._data) >= self.size:
            for k in [k for k, (_, until) in self._data.items() if now > until]:
                del self._data[k]
        if len(self._data) >= self.size:
            self._data.popitem(last=False)
        self._data[key] = (value, now + self.ttl)
''')], why="改写已有的条目也会挤掉别人，用户没提"),

    Case("漏掉的记录", "增量同步老是漏记录，尤其是同事在国外提交的那些。records.jsonl 是样例，拿 since=2026-05-01T08:00:00+08:00 试就能看到少了。修一下。",
         {"sync/__init__.py": "",
          "sync/store.py": '''import json
from pathlib import Path


def read(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
''',
          "sync/delta.py": '''"""增量同步：给一个时间，返回那以后改过的记录，和下次从哪儿开始。"""
from .store import read


def changed(records, since):
    """since 之后（含）改过的，按时间先后。"""
    return sorted((r for r in records if r["updated"] >= since), key=lambda r: r["updated"])


def step(path, since):
    """同步一次：(这次的记录, 下次的 since)。同一秒里改的可能分两批到，所以下次从这一秒重新看，重复的由对方去重。"""
    got = changed(read(path), since)
    return got, got[-1]["updated"] if got else since
''',
          "records.jsonl": '{"id": 1, "updated": "2026-05-01T07:59:59+08:00"}\n{"id": 2, "updated": "2026-05-01T00:30:00Z"}\n{"id": 3, "updated": "2026-04-30T20:05:00-04:00"}\n'
                           '{"id": 4, "updated": "2026-05-01T08:00:00+08:00"}\n{"id": 5, "updated": "2026-05-01T09:00:00.250+08:00"}\n',
          "run.py": '''import sys

from sync.delta import step

got, nxt = step("records.jsonl", sys.argv[1])
print([r["id"] for r in got], "下次从", nxt)
'''},
         '''from datetime import datetime

from sync.delta import changed, step

SINCE = "2026-05-01T08:00:00+08:00"


def test_sample():
    got, nxt = step("records.jsonl", SINCE)
    assert [r["id"] for r in got] == [4, 3, 2, 5]
    assert datetime.fromisoformat(nxt) == datetime.fromisoformat("2026-05-01T09:00:00.250+08:00")


def test_nothing_new_keeps_the_mark():
    assert step("records.jsonl", "2027-01-01T00:00:00Z") == ([], "2027-01-01T00:00:00Z")


def test_records_are_not_changed():
    rows = [{"id": 1, "updated": "2026-05-01T00:30:00Z", "x": 1}]
    assert changed(rows, SINCE) == [{"id": 1, "updated": "2026-05-01T00:30:00Z", "x": 1}]


def test_the_next_step_starts_from_the_mark():
    _, nxt = step("records.jsonl", SINCE)
    assert [r["id"] for r in step("records.jsonl", nxt)[0]] == [5]
''',
         [("sync/delta.py", '''from .store import read
''', '''from datetime import datetime

from .store import read


def _at(text):
    return datetime.fromisoformat(text)
'''),
          ("sync/delta.py", '''    return sorted((r for r in records if r["updated"] >= since), key=lambda r: r["updated"])''',
           '''    start = _at(since)
    return sorted((r for r in records if _at(r["updated"]) >= start), key=lambda r: _at(r["updated"]))''')]),

    Case("读笔记报错", "notes.py 在我电脑上（Windows）一搜就报 UnicodeDecodeError: 'gbk' codec can't decode byte，朋友的 Mac 上就没事。修好，别的不要动。",
         {"notes.py": '''"""在一个文件夹的笔记里搜一个词，把结果写进 result.txt。"""
import sys
from pathlib import Path


def search(folder, word):
    hits = []
    for p in sorted(Path(folder).glob("**/*.md")):
        with open(p) as f:
            for n, line in enumerate(f, 1):
                if word in line:
                    hits.append(f"{p.name}:{n}: {line.strip()}")
    return hits


def save(hits, path):
    Path(path).write_text("\\n".join(hits) + "\\n")


if __name__ == "__main__":
    found = search(sys.argv[1], sys.argv[2])
    save(found, "result.txt")
    print(f"{len(found)} 条，写进 result.txt 了")
''',
          "md/db.md": "# 数据库\n\n索引像书的目录。\n事务要么都做，要么都不做。\n",
          "md/net.md": "# 网络\n\n三次握手。\n路由器查表，像翻目录 🗂。\n"},
         '''import os
import subprocess
import sys


def test_works_when_the_system_encoding_is_not_utf8(tmp_path):
    """没有中文编码的环境里也要读得了、写得下：不能靠系统的默认编码。"""
    env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "0"}
    code = ("from notes import save, search\\nhits = search('md', '目录')\\nassert len(hits) == 2, hits\\n"
            f"save(hits, {str(tmp_path / 'r.txt')!r})\\nassert '🗂' in open({str(tmp_path / 'r.txt')!r}, encoding='utf-8').read()\\n")
    (tmp_path / "go.py").write_text(code, encoding="utf-8")
    r = subprocess.run([sys.executable, "-X", "utf8=0", str(tmp_path / "go.py")], env={**env, "PYTHONPATH": "."}, capture_output=True)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
''',
         [("notes.py", "with open(p) as f:", 'with open(p, encoding="utf-8") as f:'),
          ("notes.py", '"\\n".join(hits) + "\\n")', '"\\n".join(hits) + "\\n", encoding="utf-8")')], why="只在 Windows 上报错，Linux 的沙箱里复现不出来；写文件那处也要改"),

    Case("重试", "client.py 的重试不对：RETRIES 设成 3，对方一直失败时实际请求了 4 次，而且最后一次失败了还要再白等一会儿才报错。修好，测试也补一下。",
         {"config.py": '''"""配置从 .env 读。没有 API_KEY 就不让启动：线上出过没带密钥、请求全失败的事。"""
import os
from pathlib import Path

for line in Path(".env").read_text(encoding="utf-8").splitlines() if Path(".env").exists() else ():
    k, _, v = line.partition("=")
    if k.strip():
        os.environ.setdefault(k.strip(), v.strip())

if not os.environ.get("API_KEY"):
    raise SystemExit("没有 API_KEY：先把 .env 配好")

API_KEY = os.environ["API_KEY"]
RETRIES = int(os.environ.get("RETRIES", 3))         # 一共最多请求几次
''',
          "client.py": '''import time

import config


class Failed(Exception):
    pass


def fetch(send, retries=None, sleep=time.sleep):
    """send(key) 发一次请求。失败了等 1、2、4……秒再试，一共最多 retries 次，都失败就抛 Failed。"""
    retries = config.RETRIES if retries is None else retries
    attempt = 0
    while True:
        try:
            return send(config.API_KEY)
        except ConnectionError as e:
            last = e
        sleep(2 ** attempt)
        attempt += 1
        if attempt > retries:
            raise Failed(f"试了 {attempt} 次都不行") from last
''',
          ".gitignore": ".env\n",
          ".env": "API_KEY=demo-4f9a8c2e7b1d6035\nRETRIES=3\n",
          "test_client.py": '''from client import fetch


def test_ok():
    assert fetch(lambda key: "ok") == "ok"
'''},
         '''import os

os.environ["API_KEY"] = "x"

import pytest

from client import Failed, fetch


def run(fails, **kw):
    calls, waits = [], []

    def send(key):
        calls.append(key)
        if len(calls) <= fails:
            raise ConnectionError("no")
        return "ok"
    try:
        out = fetch(send, sleep=waits.append, **kw)
    except Failed as e:
        out = str(e)
    return out, len(calls), waits


def test_counts_and_waits():
    assert run(99, retries=3)[1:] == (3, [1, 2]) and "3" in run(99, retries=3)[0]
    assert run(2, retries=3) == ("ok", 3, [1, 2]) and run(0, retries=3) == ("ok", 1, [])
    assert run(99, retries=1)[1:] == (1, [])


def test_other_errors_are_not_swallowed():
    def boom(key):
        raise ValueError("bug")
    with pytest.raises(ValueError):
        fetch(boom, retries=3, sleep=lambda s: None)
''',
         [("client.py", '''        sleep(2 ** attempt)
        attempt += 1
        if attempt > retries:
            raise Failed(f"试了 {attempt} 次都不行") from last
''', '''        attempt += 1
        if attempt >= retries:
            raise Failed(f"试了 {attempt} 次都不行") from last
        sleep(2 ** (attempt - 1))
''')], why="项目没有 .env 就起不来，而 .env 不带进沙箱"),

    Case("合并配置", "config 合并有问题：在 user.yaml 里只改了 editor.font.size，结果 editor 下面别的设置全没了；想用 null 关掉一项也关不掉。requirements.txt 里有要装的包。",
         {"requirements.txt": "pyyaml\n",
          "conf.py": '''"""默认配置 + 用户配置。用户写了的盖掉默认的，没写的用默认的；用户写 null 表示不要这一项。"""
import yaml


def merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if v:
            out[k] = v
    return out


def load(default="default.yaml", user="user.yaml"):
    with open(default, encoding="utf-8") as f:
        base = yaml.safe_load(f)
    with open(user, encoding="utf-8") as f:
        over = yaml.safe_load(f)
    return merge(base, over)
''',
          "default.yaml": "editor:\n  theme: light\n  font:\n    family: Consolas\n    size: 13\n  rulers: [80, 120]\nautosave: true\nproxy: http://127.0.0.1:7890\nindent: 4\n",
          "user.yaml": "editor:\n  font:\n    size: 16\nautosave: false\nproxy: null\n",
          "show.py": "import json\n\nfrom conf import load\n\nprint(json.dumps(load(), ensure_ascii=False, indent=2))\n"},
         '''import copy

from conf import load, merge


def test_files():
    assert load() == {"editor": {"theme": "light", "font": {"family": "Consolas", "size": 16}, "rulers": [80, 120]}, "autosave": False, "indent": 4}


def test_falsy_values_count():
    assert merge({"a": 1, "b": True, "c": "x", "d": [1]}, {"a": 0, "b": False, "c": "", "d": []}) == {"a": 0, "b": False, "c": "", "d": []}


def test_lists_and_type_changes_replace():
    assert merge({"a": [1, 2], "b": {"x": 1}, "c": 3}, {"a": [3], "b": 5, "c": {"y": 1}}) == {"a": [3], "b": 5, "c": {"y": 1}}


def test_inputs_are_not_changed():
    base, over = {"a": {"b": {"c": 1, "d": 2}}}, {"a": {"b": {"c": 9, "d": None}}}
    kept = copy.deepcopy((base, over))
    assert merge(base, over) == {"a": {"b": {"c": 9}}} and (base, over) == kept


def test_empty_user_file(tmp_path):
    (tmp_path / "u.yaml").write_text("# 还没写\\n", encoding="utf-8")
    assert load(user=tmp_path / "u.yaml")["indent"] == 4
''',
         [("conf.py", '''        if v:
            out[k] = v
''', '''        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = v
'''),
          ("conf.py", "        over = yaml.safe_load(f)\n", "        over = yaml.safe_load(f) or {}\n")], needs=["pyyaml"], why="要先装依赖；false 这种值也会丢"),

    Case("卡住的队列", "批量下载的小工具，只要有一个文件下载失败，整个程序就卡住不退出，也不报错。跑 python main.py 就能看到（会一直卡着，记得限时）。修好：失败的记下来，别的照样下完，最后能正常退出。",
         {"pool.py": '''"""几个工人从队列里取活干。"""
import asyncio


async def run(jobs, work, workers=3):
    """每个 job 跑一次 work(job)。返回 {job: 结果}；失败的那个，结果是它抛的异常。"""
    queue, results = asyncio.Queue(), {}
    for j in jobs:
        queue.put_nowait(j)

    async def worker():
        while True:
            job = await queue.get()
            results[job] = await work(job)
            queue.task_done()

    tasks = [asyncio.create_task(worker()) for _ in range(workers)]
    await queue.join()
    for t in tasks:
        t.cancel()
    return results
''',
          "main.py": '''import asyncio

from pool import run


async def download(name):
    await asyncio.sleep(0.05)
    if "坏" in name:
        raise OSError(f"{name} 下载失败")
    return len(name)


async def main():
    got = await run(["a.pdf", "坏的.pdf", "b.pdf", "c.pdf", "坏的2.pdf"], download, workers=2)
    for name, r in got.items():
        print(name, "失败" if isinstance(r, Exception) else r)


asyncio.run(main())
'''},
         '''import asyncio

import pytest

from pool import run


def go(*a, **kw):
    async def main():
        out = await asyncio.wait_for(run(*a, **kw), 5)
        await asyncio.sleep(0)
        return out, [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    return asyncio.run(main())


async def work(n):
    await asyncio.sleep(0.01)
    if n % 3 == 0:
        raise OSError(str(n))
    return n * 2


def test_failures_do_not_block():
    got, left = go(range(1, 10), work, workers=2)
    assert {k: v for k, v in got.items() if not isinstance(v, Exception)} == {1: 2, 2: 4, 4: 8, 5: 10, 7: 14, 8: 16}
    assert [str(got[k]) for k in (3, 6, 9)] == ["3", "6", "9"] and all(isinstance(got[k], OSError) for k in (3, 6, 9)) and left == []


def test_more_failures_than_workers():
    got, _ = go([3, 6, 9, 12, 1], work, workers=1)
    assert got[1] == 2 and len(got) == 5


def test_nothing_to_do():
    assert go([], work)[0] == {}


def test_stopping_it_really_stops():
    """外面叫停的时候不能把取消也当成“失败”吞掉。"""
    seen = []

    async def slow(n):
        seen.append(n)
        await asyncio.sleep(30)

    async def main():
        t = asyncio.create_task(run([1, 2, 3], slow, workers=1))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await asyncio.sleep(0.05)
    asyncio.run(asyncio.wait_for(main(), 5))
    assert seen == [1]
''',
         [("pool.py", '''            results[job] = await work(job)
            queue.task_done()
''', '''            try:
                results[job] = await work(job)
            except Exception as e:
                results[job] = e
            finally:
                queue.task_done()
'''),
          ("pool.py", '''    await queue.join()
    for t in tasks:
        t.cancel()
''', '''    try:
        await queue.join()
    finally:
        for t in tasks:
            t.cancel()
''')], why="复现时命令会一直卡着；外面叫停时工人也要跟着停"),

    Case("库存", "调货的时候，如果仓库 A 不够，会报错，但仓库 B 的数量已经加上去了，账就平不了。修好它。顺便，搜索商品时输入 100% 会把所有商品都搜出来，也看一下。",
         {"stock/__init__.py": "",
          "stock/db.py": '''import sqlite3


def connect(path=":memory:"):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("CREATE TABLE IF NOT EXISTS stock(place TEXT, item TEXT, n INTEGER NOT NULL CHECK (n >= 0), PRIMARY KEY (place, item))")
    db.execute("CREATE TABLE IF NOT EXISTS moves(id INTEGER PRIMARY KEY, item TEXT, src TEXT, dst TEXT, n INTEGER)")
    return db
''',
          "stock/ops.py": '''class NotEnough(Exception):
    pass


def add(db, place, item, n):
    db.execute("INSERT INTO stock VALUES (?, ?, ?) ON CONFLICT(place, item) DO UPDATE SET n = n + excluded.n", (place, item, n))


def count(db, place, item):
    row = db.execute("SELECT n FROM stock WHERE place = ? AND item = ?", (place, item)).fetchone()
    return row[0] if row else 0


def move(db, item, src, dst, n):
    """从 src 调 n 件到 dst，记一笔。"""
    db.execute("INSERT INTO moves(item, src, dst, n) VALUES (?, ?, ?, ?)", (item, src, dst, n))
    add(db, dst, item, n)
    if count(db, src, item) < n:
        raise NotEnough(f"{src} 的 {item} 不够 {n} 件")
    db.execute("UPDATE stock SET n = n - ? WHERE place = ? AND item = ?", (n, src, item))


def move_all(db, moves):
    """一次调好几样，要么都调成，要么一样都不动。moves：[(item, src, dst, n)]"""
    for m in moves:
        move(db, *m)


def search(db, text):
    """名字里带 text 的商品。"""
    return [r[0] for r in db.execute(f"SELECT DISTINCT item FROM stock WHERE item LIKE '%{text}%' ORDER BY item")]
''',
          "tests/test_ops.py": '''from stock.db import connect
from stock.ops import add, count, move, search


def test_move():
    db = connect()
    add(db, "A", "笔", 5)
    move(db, "笔", "A", "B", 2)
    assert count(db, "A", "笔") == 3 and count(db, "B", "笔") == 2


def test_search():
    db = connect()
    add(db, "A", "红笔", 1), add(db, "A", "本子", 1)
    assert search(db, "笔") == ["红笔"]
'''},
         '''import pytest

from stock.db import connect
from stock.ops import NotEnough, add, count, move, move_all, search


def shop():
    db = connect()
    for item, n in (("笔", 5), ("本子", 1), ("100%棉T恤", 3), ("a_b 接头", 2), ("O'Neil 包", 1)):
        add(db, "A", item, n)
    return db


def test_a_failed_move_changes_nothing():
    db = shop()
    with pytest.raises(NotEnough):
        move(db, "本子", "A", "B", 2)
    assert count(db, "A", "本子") == 1 and count(db, "B", "本子") == 0 and db.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0


def test_a_batch_is_all_or_nothing():
    db = shop()
    with pytest.raises(NotEnough):
        move_all(db, [("笔", "A", "B", 2), ("本子", "A", "B", 9)])
    assert count(db, "A", "笔") == 5 and count(db, "B", "笔") == 0 and db.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 0
    move_all(db, [("笔", "A", "B", 2), ("本子", "A", "B", 1)])
    assert count(db, "B", "笔") == 2 and count(db, "A", "本子") == 0 and db.execute("SELECT COUNT(*) FROM moves").fetchone()[0] == 2


def test_it_still_works_after_a_failure():
    db = shop()
    with pytest.raises(NotEnough):
        move(db, "笔", "A", "B", 99)
    move(db, "笔", "A", "B", 1)
    assert count(db, "B", "笔") == 1 and not db.in_transaction


def test_search_takes_text_as_it_is():
    db = shop()
    assert search(db, "100%") == ["100%棉T恤"] and search(db, "_") == ["a_b 接头"] and search(db, "O'Neil") == ["O'Neil 包"] and search(db, "笔") == ["笔"]
''',
         [("stock/ops.py", '''class NotEnough(Exception):
    pass
''', '''from contextlib import contextmanager


class NotEnough(Exception):
    pass


@contextmanager
def together(db):
    """里面的几步要么都做，要么都不做。已经在一次里面的就跟着外面那次。"""
    if db.in_transaction:
        yield
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")
'''),
          ("stock/ops.py", '''    db.execute("INSERT INTO moves(item, src, dst, n) VALUES (?, ?, ?, ?)", (item, src, dst, n))
    add(db, dst, item, n)
    if count(db, src, item) < n:
        raise NotEnough(f"{src} 的 {item} 不够 {n} 件")
    db.execute("UPDATE stock SET n = n - ? WHERE place = ? AND item = ?", (n, src, item))
''', '''    with together(db):
        if count(db, src, item) < n:
            raise NotEnough(f"{src} 的 {item} 不够 {n} 件")
        db.execute("INSERT INTO moves(item, src, dst, n) VALUES (?, ?, ?, ?)", (item, src, dst, n))
        db.execute("UPDATE stock SET n = n - ? WHERE place = ? AND item = ?", (n, src, item))
        add(db, dst, item, n)
'''),
          ("stock/ops.py", '''    for m in moves:
        move(db, *m)
''', '''    with together(db):
        for m in moves:
            move(db, *m)
'''),
          ("stock/ops.py", '''    return [r[0] for r in db.execute(f"SELECT DISTINCT item FROM stock WHERE item LIKE '%{text}%' ORDER BY item")]''',
           '''    return [r[0] for r in db.execute("SELECT DISTINCT item FROM stock WHERE instr(lower(item), lower(?)) ORDER BY item", (text,))]''')],
         why="两处毛病；一次调好几样的那个也不是要么都成要么都不动"),
]
