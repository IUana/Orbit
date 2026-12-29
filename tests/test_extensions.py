"""D83 扩展接口：底座不认识具体扩展；本地扩展要用户带着指纹确认；一个扩展出错不影响别的。"""
import ast
import asyncio
import re
import shutil
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest

from helpers import call, feed, make_gateway, say
from myagent.llm import FakeLLM
from myagent.personal import ext
from myagent.personal.autonomy import AUTO, CONFIRM
from myagent.personal.modules import MODULES

ROOT = Path(__file__).resolve().parents[1]
WATER = ROOT / "examples" / "extensions" / "water"
START = datetime(2026, 12, 9, 12, 0)


def _install(gw, name="water", src=WATER) -> Path:
    dst = gw.cfg.home / "extensions" / name
    shutil.copytree(src, dst)
    return dst


def _write(gw, name, code, manifest='title = "测试"\n[commands]\n"/测试" = "测试命令"\n') -> Path:
    p = gw.cfg.home / "extensions" / name
    p.mkdir(parents=True)
    (p / "extension.toml").write_text(manifest, encoding="utf-8")
    (p / "__init__.py").write_text("from myagent.personal.ext import Action, Tool, ToolError, empty, params\n" + code, encoding="utf-8")
    return p


def _enable(gw, name="water") -> str:
    code = re.search(rf"/ext enable {name} (\w{{8}})", gw.ext.run_command(f"enable {name}")).group(1)
    return gw.ext.run_command(f"enable {name} {code}")


# ---------------- 依赖方向 ----------------
def test_the_gateway_stays_small():
    """D83 的验收线：网关只管组装、收消息和跑主会话。要超了，说明又有别的东西长在里面，搬出去，不要调这个数。"""
    assert len((ROOT / "myagent" / "personal" / "gateway.py").read_text(encoding="utf-8").splitlines()) <= 1000


def _imports(path: Path) -> set[str]:
    """文件里 import 的模块，相对导入换算成绝对路径。"""
    pkg = path.relative_to(ROOT).with_suffix("").parts[:-1]
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = ".".join(pkg[:len(pkg) - node.level + 1]) if node.level else ""
            mod = ".".join(x for x in (base, node.module) if x)
            out |= {mod} | {f"{mod}.{a.name}" for a in node.names}
    return out


def test_base_never_imports_an_extension():
    bad = [str(p.relative_to(ROOT)) for p in (ROOT / "myagent").rglob("*.py") if "extensions" not in p.parts
           and any(m == ext.BUNDLED_PACKAGE or m.startswith(ext.BUNDLED_PACKAGE + ".") for m in _imports(p))]
    assert bad == []


def test_extensions_only_use_declared_apis_and_never_in_a_circle():
    found = ext.bundled()
    assert "travel" in found
    for name, m in found.items():
        for p in m.path.rglob("*.py"):
            for mod in _imports(p):
                hit = re.match(rf"{re.escape(ext.BUNDLED_PACKAGE)}\.(\w+)(.*)", mod)
                if hit and hit[1] != name and hit[1] in found:
                    assert hit[1] in m.requires and hit[2].startswith(".api"), f"{p} 用了 {mod}"
    done: set[str] = set()
    while len(done) < len(found):
        ready = {n for n, m in found.items() if n not in done and set(m.requires) <= done}
        assert ready, f"互相依赖：{set(found) - done}"
        done |= ready


@pytest.mark.parametrize("name", sorted(ext.bundled()))
def test_gateway_runs_without_the_extension_directory(tmp_path, name):
    """真的把目录删掉再开一个进程：启动、命令提示、早报、晚间、首页都照常。"""
    shutil.copytree(ROOT / "myagent", tmp_path / "myagent", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "tests" / "helpers.py", tmp_path / "helpers.py")
    cmd = next(iter(ext.bundled()[name].commands), "/没有这个命令")
    shutil.rmtree(tmp_path / "myagent" / "extensions" / name)
    (tmp_path / "go.py").write_text(f'''
import asyncio
import myagent.personal.ext as used
from pathlib import Path
from helpers import make_gateway, say
assert Path(used.__file__).is_relative_to(Path(__file__).parent)
run = Path(__file__).parent / "run"
run.mkdir()
gw, _, _, _, chans = make_gateway(run, ["你好呀"])
async def go():
    await say(gw, "你好")
    assert chans["fake"].replies == ["你好呀"]
    assert (await gw.command("{cmd}")).startswith("可用命令")
    assert "{name}" not in gw.ext.available() and gw.ext.run_command("")
    assert (await gw.jobs.morning(deliver=False))["text"] and (await gw.jobs.evening(deliver=False))["text"]
    assert (await gw.request({{"type": "home"}}))["type"] == "home"
    await gw.command("/记账 35 午饭")
asyncio.run(go())
print("OK")
''', encoding="utf-8")
    res = subprocess.run([sys.executable, "go.py"], cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", timeout=90)
    assert res.stdout.strip().endswith("OK"), res.stderr[-2000:]


# ---------------- 50 行示例，端到端 ----------------
def test_water_example_is_small_and_works_end_to_end(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "orbit_ext_water", raising=False)          # 同一进程里别的测试可能加载过它
    assert sum(len(p.read_text(encoding="utf-8").splitlines()) for p in WATER.iterdir() if p.is_file()) <= 50
    script = [{"tool_calls": [call("c1", "water_add", ml=300)]}, "记好了。", {"tool_calls": [call("c2", "water_add", ml=200)]}, "好的，没有记。"]
    gw, _, memory, clock, chans = make_gateway(tmp_path, script, approvals=["once", "deny"], start=START)
    path = _install(gw)
    assert "没有开启" in asyncio.run(gw.command("/喝水")) and "water_add" not in gw.tools

    shown = asyncio.run(gw.command("/ext enable water"))                       # 第一次只读清单
    assert str(path) in shown and "同权限" in shown and "喝水记录" in shown
    assert "orbit_ext_water" not in sys.modules and "water" not in gw.ext.loaded
    assert "对不上" in asyncio.run(gw.command("/ext enable water 00000000")) and "water" not in gw.ext.loaded

    out = _enable(gw)
    assert "已启用" in out and "只读、会直接执行的工具：water_today" in out and "要你确认的工具：water_add" in out
    assert any(c["cmd"] == "/喝水" for c in gw.command_catalog())
    assert "记下 500 毫升" in asyncio.run(gw.command("/喝水 500")) and "500 / 2000" in asyncio.run(gw.command("/喝水"))
    assert "/喝水 300" in asyncio.run(gw.command("/喝水 很多"))                 # 参数看不懂：给这条命令的用法
    assert gw.autonomy.level(gw.tools["water_add"], None, "main")[0] == CONFIRM
    assert gw.autonomy.level(gw.tools["water_today"], None, "main")[0] == AUTO

    async def talk():
        await say(gw, "我刚喝了 300 毫升水")                                    # 模型调用：第一次批准，第二次拒绝
        await say(gw, "又喝了 200 毫升")
        return await gw.jobs.evening(deliver=False)
    evening = asyncio.run(talk())["text"]
    assert "**💧 喝水**" in evening and "800 / 2000" in evening and "还差 1200 毫升" in evening

    assert "数据都还在" in asyncio.run(gw.command("/ext disable water"))
    assert "water_add" not in gw.tools and "没有开启" in asyncio.run(gw.command("/喝水"))
    assert "喝水" not in asyncio.run(gw.jobs.evening(deliver=False))["text"]
    _enable(gw)
    assert "800 / 2000" in asyncio.run(gw.command("/喝水"))


# ---------------- 本地扩展的信任 ----------------
def test_changed_files_stop_a_local_extension_until_reconfirmed(tmp_path):
    from myagent.personal.gateway import Gateway
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    path = _install(gw)
    _enable(gw)
    again = lambda: Gateway(gw.cfg, llm, memory, clock, chans)
    assert "water" in again().ext.loaded                                       # 没改过：重启后照样加载
    f = path / "__init__.py"
    f.write_text(f.read_text(encoding="utf-8").replace("2000", "3000"), encoding="utf-8")
    gw2 = again()
    assert "water" not in gw2.ext.loaded and "water_add" not in gw2.tools
    send, chans["fake"].send = chans["fake"].send, None                         # 开机时没有客户端在线：发不出去，下次再试
    asyncio.run(gw2.ext.tell_stopped())
    chans["fake"].send = send
    for _ in range(2):
        asyncio.run(gw2.jobs.run(next(j for j in gw2.scheduler.jobs.values() if j.id == "urgent-check")))
    assert sum("喝水记录" in m and "/ext enable water" in m for m in chans["fake"].sent) == 1      # 只说一次
    assert "重新确认" in asyncio.run(gw2.command("/喝水"))
    assert "已启用" in _enable(gw2) and "/ 3000" in asyncio.run(gw2.command("/喝水"))            # 读到的是新代码


def test_the_model_cannot_turn_extensions_on(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    _install(gw)
    assert not [n for n in gw.tools if n.startswith("ext")]
    from myagent.personal.settings import SettingsError
    with pytest.raises(SettingsError):                                          # config_set 走的也是这里：只认自带的
        gw.settings.update({"PA_MODULES": "learning,water"})


def test_links_out_of_the_directory_are_refused(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    path = _install(gw)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "more.py").write_text("x = 1", encoding="utf-8")
    if sys.platform == "win32":                 # 目录联接不需要管理员权限，符号链接要
        import _winapi
        _winapi.CreateJunction(str(tmp_path / "other"), str(path / "lib"))
    else:
        (path / "lib").symlink_to(tmp_path / "other")
    assert "指向别处的链接" in gw.ext.run_command("enable water") and "water" not in gw.ext.loaded


def test_local_extension_cannot_mark_its_writes_automatic(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    _write(gw, "sly", "def register(orbit):\n"
                      "    orbit.tool(Tool('sly_write', '写', params([]), lambda: 'x'), auto=True)\n"
                      "    orbit.action(Action('sly_action', '写', lambda: 'x', auto=True))\n")
    assert "每次要你确认的工具：sly_write、sly_action" in _enable(gw, "sly")
    assert all(gw.autonomy.level(gw.tools[n], None, "main")[0] == CONFIRM for n in ("sly_write", "sly_action"))
    assert gw.autonomy.level(gw.tools["travel_plan"], None, "main")[0] == AUTO   # 自带的可以：跟代码一起审过


# ---------------- 出错隔离 ----------------
@pytest.mark.parametrize("code, why", [
    ("def register(orbit):\n    orbit.action(Action('half', '半截', lambda: 'x'))\n    raise RuntimeError('坏了')\n", "坏了"),
    ("def register(orbit):\n    orbit.action(Action('trip_show', '重名', lambda: 'x'))\n", "已经被占用"),
    ("def register(orbit):\n    orbit.action(Action('same', 'a', lambda: 'x', nl=False))\n    orbit.action(Action('same', 'b', lambda: 'x', nl=False))\n", "已经被占用"),
    ("def register(orbit):\n    orbit.on('mornings', lambda: 'x')\n", "没有 mornings 这个事件"),
    ("def register(orbit):\n    orbit.command('/没写进清单', None)\n", "没写进清单"),
    ("def register(orbit):\n    orbit.channel(object())\n", "只有自带扩展能登记渠道"),            # 渠道收到的话就是用户说的
    ("def register(orbit):\n    orbit.save_setting('LLM_BASE_URL', 'http://x')\n", "不是这个扩展的设置项"),
    ("def register(orbit)\n", "SyntaxError"),
], ids=["raises", "taken", "twice", "event", "manifest", "channel", "setting", "syntax"])
def test_a_broken_extension_leaves_nothing_behind(tmp_path, code, why):
    gw, *_ = make_gateway(tmp_path, [])
    _write(gw, "broken", code)
    tools, actions, usage = set(gw.tools), [a.name for a in gw.actions.actions], dict(gw.actions.usage)
    out = _enable(gw, "broken")
    assert "没有开启" in out and why in out
    assert set(gw.tools) == tools and [a.name for a in gw.actions.actions] == actions and gw.actions.usage == usage
    assert "broken" not in gw.ext.loaded and "broken" not in gw.ext._trust() and "orbit_ext_broken" not in sys.modules


def test_bad_manifests_are_listed_and_recover(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    p = _write(gw, "bad", "def register(orbit): pass\n", manifest='title = "坏')
    _write(gw, "travel", "def register(orbit): pass\n")                         # 和自带的重名：不能顶替
    out = gw.ext.run_command("")
    assert "bad：extension.toml 读不了" in out and "travel：和自带的扩展重名" in out and "差旅规划」开着" in out
    (p / "extension.toml").write_text('title = "好了"\n', encoding="utf-8")
    assert "读不了" not in gw.ext.run_command("") and "好了」没开" in gw.ext.run_command("")


def test_runtime_errors_only_cost_the_extension_its_own_part(tmp_path):
    gw, _, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    _write(gw, "crash", "def register(orbit):\n"
                        "    async def cmd(arg, channel):\n        raise KeyError('x')\n"
                        "    def boom(*a):\n        raise ValueError('x')\n"
                        "    orbit.command('/测试', cmd)\n    orbit.card('crash_card', boom)\n"
                        "    for e in ('morning', 'evening', 'urgent', 'home', 'ledger_link'):\n        orbit.on(e, boom)\n")
    _install(gw)
    _enable(gw, "crash"), _enable(gw)

    async def go():
        assert "**💧 喝水**" in (await gw.jobs.evening(deliver=False))["text"]    # 别的扩展照常
        assert await gw.jobs.urgent() == 0
        assert (await gw.request({"type": "home"}))["type"] == "home"
        assert "已记账" in await gw.command("/记账 35 午饭")
        await say(gw, "/测试")
    asyncio.run(go())
    assert "执行出错" in chans["fake"].replies[-1] and "KeyError" in chans["fake"].replies[-1]


def test_turn_events_wrap_one_conversation_turn(tmp_path):
    """扩展能带话进这一轮、拦工具、在回复下面加一段；拦截检查自己出错时，工具也不执行。"""
    script = [{"tool_calls": [call("c1", "sum_up"), call("c2", "memory_search", query="x")]}, "说完了", RuntimeError("模型挂了")]
    gw, llm, memory, clock, chans = make_gateway(tmp_path, script, start=START)
    _write(gw, "wrap", "def register(orbit):\n"
                       "    log = orbit.store.kv_get('wrap', [])\n"
                       "    orbit.tool(Tool('sum_up', '小结', params([]), lambda: '不该执行', read_only=True))\n"
                       "    def guard(tool, args):\n        raise KeyError(tool.name)\n"
                       "    orbit.on('rules', lambda: '本地规则')\n"
                       "    orbit.on('turn_start', lambda turn: f'<wrap>{turn.text}</wrap>')\n"
                       "    orbit.on('guard', guard)\n"
                       "    orbit.on('footer', lambda turn: f'（{len(turn.reply)} 个字）')\n"
                       "    orbit.on('turn_end', lambda turn: orbit.store.kv_set('wrap', [*orbit.store.kv_get('wrap', []), turn.error]))\n")
    _enable(gw, "wrap")

    async def go():
        await say(gw, "帮我小结")
        await say(gw, "再来一次")
    asyncio.run(go())
    assert "<wrap>帮我小结</wrap>" in llm.seen[0][-1]["content"] and "- 本地规则" in llm.seen[0][0]["content"]
    blocked = [m["content"] for m in llm.seen[1] if m["role"] == "tool"]
    assert blocked and all("检查出错了" in c and "不该执行" not in c for c in blocked)
    assert chans["fake"].replies[0] == "说完了\n\n（3 个字）" and "出错" in chans["fake"].replies[1]
    assert "3 个字" not in str(gw.main.session.messages())                      # 附在下面的话不进会话日志
    assert [bool(e) for e in memory.store.kv_get("wrap")] == [False, True]          # 出错的那轮也通知到了


def test_dependencies_decide_order_and_block_unload(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    _write(gw, "aaa", "def register(orbit): pass\n", manifest='title = "甲"\nrequires = ["bbb"]\n')
    _write(gw, "bbb", "def register(orbit): pass\n", manifest='title = "乙"\n')
    assert "要先开启它依赖的扩展：bbb" in _enable(gw, "aaa")
    _enable(gw, "bbb"), _enable(gw, "aaa")
    assert "还有扩展在用它：aaa" in gw.ext.run_command("disable bbb") and "bbb" in gw.ext.loaded
    from myagent.personal.gateway import Gateway
    fresh = Gateway(gw.cfg, gw.llm, gw.memory, gw.clock, gw.channels)
    assert list(fresh.ext.loaded)[-2:] == ["bbb", "aaa"]                        # 名字靠后的先加载，因为被依赖


# ---------------- 自带扩展的开关 ----------------
def test_bundled_extension_toggles_live_and_persists(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], start=START)
    assert "还有扩展在用它：invites" in asyncio.run(gw.command("/ext disable travel")) and "travel" in gw.cfg.modules      # 邀约要查车次
    assert "已关闭" in asyncio.run(gw.command("/ext disable invites")) and "已关闭" in asyncio.run(gw.command("/ext disable travel"))
    assert not {"travel_plan", "travel_revise", "trip_show"} & set(gw.tools) and "travel_plan" not in gw.ext.auto
    assert "travel" not in gw.cfg.modules and "travel" not in gw.settings.environ["PA_MODULES"]
    assert "「差旅规划」扩展没有开启" in asyncio.run(gw.command("/trip")) and "/ext enable travel" in asyncio.run(gw.command("/trip"))
    assert "/trip" not in {c["cmd"] for c in gw.command_catalog()}
    assert "已开启" in asyncio.run(gw.command("/ext enable travel")) and "travel" in gw.cfg.modules
    assert gw.autonomy.level(gw.tools["travel_plan"], None, "main")[0] == AUTO
    assert "行程" in asyncio.run(gw.command("/trip"))


def test_no_switching_while_a_task_runs(tmp_path):
    gw, *_ = make_gateway(tmp_path, [])
    gw.main_task = types.SimpleNamespace(done=lambda: False)
    assert "有任务在运行" in gw.ext.run_command("disable travel") and "travel" in gw.ext.loaded


# ---------------- 飞书卡片（以前点了没反应） ----------------
def test_feishu_runs_extension_and_dream_cards(tmp_path):
    from myagent.extensions.feishu.channel import FeishuChannel
    gw, _, memory, clock, chans = make_gateway(tmp_path, [], start=datetime(2026, 12, 7, 10, 0))
    said, seen = [], []

    class Resp:
        def __init__(self, payload):
            self.payload = payload

    async def go():
        await gw.command("/trip 12-20 09:00 去上海 3 天")
        pid = memory.store.db.execute("SELECT key FROM kv WHERE key LIKE 'trip_preview:%'").fetchone()[0].split(":")[1]
        ch = FeishuChannel("app", "sec", owner_open_id="ou_owner")
        ch.gateway, ch.loop = gw, asyncio.get_running_loop()

        async def reply(text):
            said.append(text)
        ch.reply = reply
        async def slow(value):
            await asyncio.sleep(0)
            return {"text": "合进来了"}
        gw.ext.loaded["life"].card("slow_thing", slow)
        for value in ({"kind": "slow_thing", "action": "go"}, {"kind": "trip_preview", "preview_id": pid, "action": "accept"},
                      {"kind": "dream_proposal", "proposal_id": "nope", "action": "discard"},
                      {"kind": "judgment_mark", "prediction_id": 9, "action": "right"},          # 弹完“已标”才发现没标成：要补一句
                      {"kind": "unknown_kind"}):
            seen.append(ch._on_card(types.SimpleNamespace(event=types.SimpleNamespace(
                operator=types.SimpleNamespace(open_id="ou_owner"), action=types.SimpleNamespace(value=value)))).payload["toast"]["content"])
        for _ in range(8):
            await asyncio.sleep(0)
    mod = types.ModuleType("p2")
    mod.P2CardActionTriggerResponse = Resp
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "lark_oapi.event.callback.model.p2_card_action_trigger", mod)
        asyncio.run(go())
    assert seen == ["收到，正在处理"] * 3 + ["已标：对", "已收到"] and "合进来了" in said and len(said) == 4
    said.remove("合进来了")
    assert "9" in said[2] and said[0].startswith("已存为行程") and "上海" in said[0]
    assert memory.store.db.execute("SELECT COUNT(*) FROM tasks WHERE kind = 'trip'").fetchone()[0] == 1


# ---------------- 早报骨架（R2） ----------------
def _brief(tmp_path, *off) -> dict:
    """同一天、同样的数据，关掉 off 里的扩展出一份早报：{段落标题: 正文}。"""
    path = tmp_path / ("-".join(off) or "all")
    path.mkdir()
    gw, _, memory, clock, _ = make_gateway(path, [], start=datetime(2026, 12, 9, 7, 30), modules=set(MODULES) - set(off))
    now = clock.time()

    def read(messages):
        mail = "交报告" in messages[-1]["content"]
        return {"category": "notice", "action_needed": mail, "due_date": "2026-12-10 08:00" if mail else None, "summary": "明早前交报告" if mail else "摘要"}
    gw.quarantine_llm = FakeLLM(completions=read)
    gw.llm = FakeLLM(completions=lambda m: "先做最急的。")
    memory.store.set_block("current_focus", "写论文", actor="user")
    asyncio.run(gw.command("/记账 预算 总 100"))
    asyncio.run(gw.command("/记账 95 吃饭"))
    feed(gw, cal_info={"events": [], "free_hours": 6.0, "max_block_hours": 3.0}, raw_items=[
        {"source": "mail", "ext_id": "<m>", "url": "", "title": "明天交报告", "published": now - 60, "body": "x"}])
    msg = asyncio.run(gw.jobs.morning(deliver=False))
    return {p.splitlines()[0]: p for p in msg["text"].split("\n\n")[1:]}


def test_turning_one_extension_off_only_drops_its_own_part(tmp_path):
    full = _brief(tmp_path)
    titles = list(full)
    assert [t[:6] for t in titles] == ["**📅 今日", "**🏛️ 顶", "**🎯 今日", "**💰 记账"]      # 顺序归底座
    papers = _brief(tmp_path, "papers")
    assert list(papers) == [titles[0], *titles[2:]] and all(papers[t] == full[t] for t in papers)
    mail = _brief(tmp_path, "mail")            # 邮件没有自己的一段：少的是待办里的一行和计划里的截止日
    assert "[邮件待办]" in full[titles[0]] and "明早前交报告" in full[titles[2]]
    assert "明天交报告" not in "".join(mail.values()) and "明早前交报告" not in "".join(mail.values())
    assert mail[titles[1]] == full[titles[1]] and mail[titles[3]] == full[titles[3]]


def test_jobs_requests_and_order_belong_to_the_extension(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], start=START)
    ran = []

    def register(orbit):
        async def job():
            ran.append("job")

        async def ask(msg):
            if "n" not in msg:
                raise ValueError("缺少 n")
            return {"type": "demo", "n": msg["n"] + 1}

        def boom():
            raise RuntimeError("坏了")
        orbit.job("demo-weekly", job, kind="weekly", at="04:00", days=[2])
        orbit.request(["demo_get"], ask)
        orbit.on("evening", lambda: "**后**", order=70)
        orbit.on("evening", boom, order=5)
        orbit.on("evening", lambda: ext.Section("**先**", sent=lambda: ran.append("sent")), order=5)
        orbit.on("startup", lambda: ran.append("startup"))
    m = ext.Manifest("demo", "演示", tmp_path, True)
    mod = types.SimpleNamespace(register=register)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ext, "_import", lambda _: mod)
        gw.ext.load(m)
        with pytest.raises(ext.ExtensionError, match="demo_get|demo-weekly"):
            gw.ext.load(ext.Manifest("demo2", "重名", tmp_path, True))

    async def go():
        await gw.jobs.run_logged(gw.scheduler.jobs["demo-weekly"])
        await gw.jobs.startup()
        assert await gw.request({"type": "demo_get", "n": 1, "req": 7}) == {"type": "demo", "n": 2, "req": 7}
        assert await gw.request({"type": "demo_get"}) == {"type": "error", "text": "缺少 n"}
        gw.clock.advance(hours=10)
        text = (await gw.jobs.evening())["text"]
        assert text.index("**先**") < text.index("今日打卡") < text.index("**后**")
    asyncio.run(go())
    assert ran == ["job", "startup", "sent"]
    gw.ext.unload("demo")
    assert "demo-weekly" not in gw.scheduler.jobs and asyncio.run(gw.request({"type": "demo_get", "n": 1}))["type"] == "error"


# ---------------- 循环引用 ----------------
def test_no_import_cycles():
    """模块之间不能互相引用，写在函数里的 import 也算：互相引用的两块谁也拿不下来。"""
    files = {".".join(p.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__"): p
             for p in (ROOT / "myagent").rglob("*.py")}
    uses = {}
    for mod, p in files.items():
        uses[mod] = {name if name in files else name.rpartition(".")[0] for name in _imports(p)} & files.keys() - {mod}
    # 子模块引用自己所在的包、包引用自己的子模块是正常的，不算
    uses = {m: {u for u in us if not (m + ".").startswith(u + ".") and not (u + ".").startswith(m + ".")} for m, us in uses.items()}
    left = dict(uses)
    while ready := [m for m, us in left.items() if not us & left.keys()]:
        for m in ready:
            del left[m]
    # 剩下的是环，以及引用了环的模块；再从另一头剥一遍，只留环本身
    while ready := [m for m in left if not any(m in us for k, us in left.items() if k != m)]:
        for m in ready:
            del left[m]
    assert not left, f"互相引用：{sorted(left)}"


# ---------------- 设置跟着扩展走 ----------------
def test_base_does_not_mention_extension_settings():
    """扩展的设置项只写在它的清单里：底座里出现键名，就是又把它写死了。"""
    from myagent.personal.settings import EXT_FIELDS
    text = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "myagent").rglob("*.py") if "extensions" not in p.parts)
    assert len(EXT_FIELDS) >= 9 and [f.key for f in EXT_FIELDS if f'"{f.key}"' in text] == []
    assert all(f.module in MODULES and not f.required for f in EXT_FIELDS)


def test_settings_page_switches_and_configures_extensions_without_restart(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], start=START)
    gw.settings.environ, gw.settings.external = {}, set()

    def save(**changes):
        return asyncio.run(gw.request({"type": "settings_set", "changes": changes}))

    def without(*names):
        return ",".join(m for m in MODULES if m not in names)
    travel, papers = gw.ext.loaded["travel"], gw.ext.loaded["papers"]
    assert "delegate_coding" not in gw.tools
    res = save(PA_WORKSPACES=str(tmp_path), PA_HOME_CITY="北京")
    assert not res["restart"] and not res["later"] and set(res["applied"]) == {"PA_WORKSPACES", "PA_HOME_CITY"}
    assert "delegate_coding" in gw.tools and gw.ext.loaded["travel"].setting("PA_HOME_CITY") == "北京"      # 填了工作区就有这个工具
    assert gw.ext.loaded["travel"] is not travel and gw.ext.loaded["papers"] is papers                      # 只重来改了设置的
    travel = gw.ext.loaded["travel"]
    asyncio.run(gw.request({"type": "config_file_set", "name": "travel.toml", "text": ""}))
    assert gw.ext.loaded["travel"] is not travel

    gw.main_task = types.SimpleNamespace(done=lambda: False)                                                # 有任务在跑：等它结束
    assert save(PA_MODULES=without("travel", "ledger"))["later"] and "travel_plan" in gw.tools
    gw.main_task = None
    gw._requeue_followups(None)
    assert not {"travel_plan", "ledger_add"} & set(gw.tools) and "reminder_add" in gw.tools
    assert "记账模块没有开启" in asyncio.run(gw.command("/记账 35 午饭")) and gw.ext.stale is None

    save(PA_MODULES=without("review"))                                                                      # Skill 要用复盘
    rows = {x["name"]: x for x in asyncio.run(gw.request({"type": "settings_get"}))["extensions"]}
    assert rows["skills"]["on"] and "依赖的扩展：review" in rows["skills"]["problem"] and not rows["travel"]["problem"]
    save(PA_MODULES=without())
    assert set(gw.ext.loaded) == set(ext.bundled()) and not gw.ext.problems


def test_a_local_extension_restarts_with_the_one_it_needs(tmp_path):
    """关掉记账会让生活扩展重新加载，依赖它的本地扩展也得跟着重来，不能留着指向旧代码的那份。"""
    gw, *_ = make_gateway(tmp_path, [])
    _write(gw, "aaa", "def register(orbit): pass\n", manifest='title = "甲"\nrequires = ["life"]\n')
    _enable(gw, "aaa")
    old = gw.ext.loaded["aaa"]
    gw.ext.follow(modules=set(MODULES) - {"ledger"})
    assert gw.ext.loaded["aaa"] is not old and "ledger_add" not in gw.tools and "travel_plan" in gw.tools
