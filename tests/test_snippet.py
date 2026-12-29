"""D98 第 4 步：聊天时跑一段代码。用假沙箱（helpers.FakeBox），测的是给它看哪些文件、回来的东西怎么收；
没有网络、只看得到给它的文件，在 tests/test_sandbox_real.py 里真的测。"""
import asyncio
import io
import os
import zipfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import FakeBox, call, make_gateway
from myagent.extensions.coding.snippet import MARK, imported, named
from myagent.extensions.feishu.channel import FeishuChannel
from myagent.personal.autonomy import DENY, builtin_level
from myagent.personal.channels import Inbound
from myagent.tools import External, ToolError

QUIET = {"morning_brief": "off", "evening_checkin": "off"}
SCORES = "姓名,数学\n甲,90\n乙,72\n"
MEAN = "rows = open('成绩.csv', encoding='utf-8').read().split()[1:]\nprint(sum(int(r.split(',')[1]) for r in rows) / len(rows))"


def desk(tmp_path, code, files=(), *, said="算一下平均分", box=None):
    """学习目录里有一张表的网关；用户说一句，模型跑一段代码再回话。"""
    notes = tmp_path / "notes"
    notes.mkdir(parents=True)
    (notes / "成绩.csv").write_text(SCORES, encoding="utf-8")

    def model(messages):
        return "算好了" if messages[-1]["role"] == "tool" else {"tool_calls": [call("r", "run_code", code=code, files=list(files))]}
    gw, llm, _, clock, chans = make_gateway(tmp_path, model, **QUIET, notes_roots=[notes])
    snip = gw.ext.loaded["coding"].cards["coding_made"].__self__
    snip.opened = []
    snip.open = snip.opened.append
    if box:
        snip.make_box = partial(box, home=tmp_path / "boxes")

    async def go():
        gw.submit(Inbound("fake", said))
        await gw.handle(gw.inbox.get_nowait())
        await gw.main_task
    asyncio.run(go())
    session = gw.main_agent().session
    told = next(m["content"] for m in session.messages() if m["role"] == "tool")
    return SimpleNamespace(gw=gw, snip=snip, ch=chans["fake"], told=told, clock=clock, session=session)


def test_it_computes_without_asking(tmp_path):
    """没填工作区也能用，不用审批，跑完沙箱就没了；学习目录里的文件和 read_note 一样，不算外部内容。"""
    d = desk(tmp_path, MEAN, ["成绩.csv"])
    assert "[退出码 0" in d.told and "81.0" in d.told and "delegate_coding" not in d.gw.tools
    assert d.ch.asked == [] and d.ch.cards == [] and d.ch.replies == ["算好了"]
    assert not d.session.holds_external() and not list((tmp_path / "boxes").iterdir())
    assert builtin_level(d.gw.tools["run_code"], None, "suggest")[0] == DENY            # 定时任务里没有它


def test_made_files_come_with_a_card(tmp_path):
    code = "open('图.png', 'wb').write(b'\\x89PNG fake')\nopen('结果.csv', 'w').write('a,b')\nopen('run.bat', 'w').write('del')\nopen('page.html', 'w').write('<script>')"
    d = desk(tmp_path, code)
    card = d.ch.cards[0]
    where = d.snip.folder / card["local"]["made"]
    assert sorted(p.name for p in where.iterdir()) == ["图.png", "结果.csv"]            # 双击会运行的不带回来
    assert "run.bat（只带回" in d.told and "page.html" in d.told and "图你自己看不到" in d.told and str(where) in d.told
    images = d.snip.request({"id": card["local"]["made"]})["images"]
    assert [i["name"] for i in images] == ["图.png"] and images[0]["src"].startswith("data:image/png;base64,")
    value = card["elements"][-1]["actions"][0]["value"]
    assert d.gw.on_card_action(value, "fake")["text"].startswith("在电脑上打开") and d.snip.opened == [str(where)]
    for bad in ("..", "../../home", "20261025-100000-zzzz", None):
        with pytest.raises(ToolError):
            d.snip.request({"id": bad})
        assert "不在了" in d.snip.on_card({"id": bad})["text"]
    assert len(d.snip.opened) == 1
    os.utime(where, (d.clock.time() - 40 * 86400,) * 2)
    d.snip.clean()
    assert not where.exists()


def test_the_phone_never_sees_the_local_part(monkeypatch):
    sent, ch = [], object.__new__(FeishuChannel)
    ch._create = lambda kind, content: sent.append(content)
    asyncio.run(ch.send_card({"elements": [], "local": {"made": "x"}}))
    assert sent == [{"elements": []}]


def test_only_files_the_user_gave(tmp_path):
    out = tmp_path / "下载"
    out.mkdir()
    (out / "账单.csv").write_text("1", encoding="utf-8")
    path = str(out / "账单.csv")
    code = "print(open('账单.csv').read())"
    d = desk(tmp_path / "a", code, [path], said=f"看看 {path.replace(chr(92), '/')} 一共多少")
    assert "[退出码 0" in d.told and d.session.holds_external()                          # 学习目录以外的，里面写什么都不能信
    d = desk(tmp_path / "b", code, [path], said=f"“{out}”里的账单.csv 一共多少")
    assert "[退出码 0" in d.told
    d = desk(tmp_path / "c", code, [path], said="帮我找找账单.csv，看一共多少")
    assert "没有在话里写过它的路径" in d.told and "[退出码" not in d.told


def test_secrets_and_our_own_data_are_never_given(tmp_path):
    given = [".env", str(tmp_path / "home" / "memory.db"), r"\\server\share\a.csv", "没有.csv", str(tmp_path / "没有.csv")]
    d = desk(tmp_path, "print(1)", said=" ".join(given))               # 用户自己写了路径也不行
    (tmp_path / "notes" / ".env").write_text("K=1")
    (tmp_path / "notes" / "sub").mkdir()
    (tmp_path / "notes" / "sub" / "成绩.csv").write_text("x", encoding="utf-8")
    (d.gw.cfg.home / "memory.db").write_text("x")
    for files in (*([f] for f in given), ["成绩.csv", "sub/成绩.csv"], ["成绩.csv"] * 11):
        with pytest.raises(ToolError):
            d.snip._given(files)
    kept = d.snip.folder / "20261025-100000-abcd"            # 它自己前面做出来的可以接着用，但算外面来的
    kept.mkdir(parents=True)
    (kept / "上次.csv").write_text("x", encoding="utf-8")
    assert d.snip._given([str(kept / "上次.csv")])[1] is True and d.snip._given(["成绩.csv"])[1] is False


def test_named_needs_the_folder_too():
    p = Path(r"C:\Users\me\Downloads\a.csv")
    assert named(p, [r"看 C:\Users\me\Downloads\a.csv"]) and named(p, ["c:/users/me/downloads 里的 A.csv"]) and named(p, [r'"C:\Users\me\Downloads\a.csv"。'])
    assert not named(p, ["a.csv"]) and not named(p, [r"C:\Users\me\Downloads2\a.csv"]) and not named(p, [r"C:\Users\me\Downloads\old\a.csv"])
    assert not named(p, [r"C:\Users\me\Downloads\a.csv.bak"])


def test_libraries_are_installed_once_and_never_with_the_files(tmp_path):
    log = []

    class Fresh(FakeBox):
        ready = False

        async def once(self, code, given, timeout, need=""):
            log.append(("once", need, len(zipfile.ZipFile(io.BytesIO(given)).namelist())))
            return ({"install": True}, b"") if need and not Fresh.ready else await super().once(code, given, timeout)

        async def shell(self, command, timeout=120):
            log.append(("install", "numpy" in command, self.dir.exists()))
            Fresh.ready = True
            return "\n[exit code 0]"
    d = desk(tmp_path, "try:\n    import pandas\nexcept ImportError:\n    pass\nprint('ok')", ["成绩.csv"], box=Fresh)
    assert log == [("once", MARK, 1), ("install", True, False), ("once", MARK, 1)] and "ok" in d.told         # 装的那次里没有用户的文件
    assert "run-code" in d.gw.memory.store.kv_get("coding_deps")
    assert imported("import numpy.linalg as l\nfrom matplotlib import pyplot\nimport json") == {"numpy", "matplotlib", "json"} and imported("1 +") == set()


def test_what_comes_back_is_not_trusted(tmp_path):
    def back(told, files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n in files:
                z.writestr(zipfile.ZipInfo(n), b"x")

        class Bad(FakeBox):
            async def once(self, *a):
                return told, buf.getvalue() if files is not None else b"junk"
        return Bad
    ok = {"code": 0, "seconds": 1, "text": "hi", "skipped": {}}
    names = ["../up.csv", "/etc/x.csv", "a\\..\\..\\b.csv", ".git/config.txt", "con.txt", "ok/fine.csv", "secrets.json"]
    d = desk(tmp_path, "1", box=back(ok, names))
    where = d.snip.folder / d.ch.cards[0]["local"]["made"]
    assert [p.relative_to(where).as_posix() for p in where.rglob("*") if p.is_file()] == ["ok/fine.csv"]
    assert not list(tmp_path.rglob("up.csv")) and not list(tmp_path.rglob("b.csv"))
    for told in ({}, {"code": "x", "seconds": 1, "text": "hi"}, {**ok, "skipped": 3}, {**ok, "seconds": None}):
        with pytest.raises(ToolError):
            d.snip.make_box = partial(back(told, []), home=tmp_path / "boxes")
            asyncio.run(d.snip.run("1"))


def test_too_long_is_said_plainly(tmp_path):
    d = desk(tmp_path, "print(1)")
    out = asyncio.run(d.snip.run("while True: pass", timeout=1))
    assert out.startswith("[跑了 1 秒还没完，停掉了]") and not isinstance(out, External)
