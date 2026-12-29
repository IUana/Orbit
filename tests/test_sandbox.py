"""D98：编码在后台的沙箱副本里做，看过再合进原项目。后台、排队、插话、用量上限在 tests/test_sandbox_queue.py。这里用假沙箱（helpers.FakeBox），测的是带什么进去、怎么合、怎么问；
真的隔离在 tests/test_sandbox_real.py（要 WSL）和 eval/escape.py。"""
import asyncio
import io
import json
import os
import sys
import zipfile
from functools import partial
from pathlib import Path

import pytest

from helpers import FakeBox, call, coded, make_gateway
from myagent.extensions.coding import DIRECT, merge, pack, view
from myagent.extensions.coding.linux import proxy
from myagent.extensions.coding.merge import Change, bad_name, plan
from myagent.personal.channels import FakeChannel, Inbound
from myagent.tools import External, command_env, make_tools

KEY = "sk-proj-" + "Ab3dEf6hIj9kLmNoPqRsT"           # 编的
QUIET = {"morning_brief": "off", "evening_checkin": "off"}


def put(root: Path, tree: dict):
    for name, text in tree.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())


def zipped(tree: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in tree.items():
            z.writestr(n, d)
    return buf.getvalue()


# ---------------- 命令看不到密钥 ----------------
def test_commands_do_not_see_secrets(tmp_path, monkeypatch):
    for k in ("LLM_API_KEY", "MAIL_PASS", "FEISHU_APP_SECRET", "GITHUB_TOKEN", "SOME_VENDOR_KEY", "DB_PASSWORD"):
        monkeypatch.setenv(k, "leaked-value-123")
    monkeypatch.setenv("MAIL_USER", "someone@example.com")
    env = command_env({"MAIL_USER"})
    assert "leaked-value-123" not in env.values() and "MAIL_USER" not in env and "PATH" in {k.upper() for k in env}
    cmd = "Get-ChildItem env: | Out-String -Width 300" if os.name == "nt" else "env"
    out = asyncio.run(make_tools(tmp_path, {"MAIL_USER"})["shell"].call(command=cmd))
    assert "leaked-value-123" not in out and "someone@example.com" not in out and "[exit code 0]" in out


def test_editing_keeps_the_line_endings(tmp_path):
    put(tmp_path, {"win.txt": "一\r\n二\r\n", "unix.txt": "一\n二\n"})
    tools = make_tools(tmp_path)
    for n in ("win.txt", "unix.txt"):
        asyncio.run(tools["edit_file"].call(path=n, old_text="一\n二", new_text="一\n三"))
    assert (tmp_path / "win.txt").read_bytes() == "一\r\n三\r\n".encode() and (tmp_path / "unix.txt").read_bytes() == "一\n三\n".encode()
    asyncio.run(tools["write_file"].call(path="win.txt", content="重写\n"))
    assert (tmp_path / "win.txt").read_bytes() == "重写\r\n".encode()


# ---------------- 带什么进去 ----------------
def test_secret_files_stay_outside(tmp_path):
    put(tmp_path, {"a.py": "x = 1\n", ".env": "K=1", ".env.local": "K=1", ".env.example": "K=", "deploy/server.pem": "x", "id_rsa": "x", ".npmrc": "x", "credentials.json": "{}",
                   "node_modules/m/index.js": "x", "keyboard.py": "x", "docs/secrets.md": "x"})
    got = pack.pick(tmp_path)
    assert set(got.files) == {"a.py", ".env.example", "keyboard.py", "docs/secrets.md"}
    assert set(got.left) == {".env", ".env.local", "deploy/server.pem", "id_rsa", ".npmrc", "credentials.json"} and set(got.left.values()) == {"密钥"}


def test_git_project_brings_untracked_but_not_ignored(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    put(tmp_path, {".gitignore": "out/\n.env\n", ".env": "K=1", "a.py": "1", "new.py": "2", "out/big.bin": "3", "dist/kept.js": "4"})
    subprocess.run(["git", "add", "a.py"], cwd=tmp_path, check=True, capture_output=True)
    got = pack.pick(tmp_path)
    assert got.git and set(got.files) == {".gitignore", "a.py", "new.py", "dist/kept.js"} and got.left == {".env": "密钥"}


def test_too_big_is_said_not_cut(tmp_path, monkeypatch):
    put(tmp_path, {"a.bin": b"0" * 5000, "b.txt": "x"})
    monkeypatch.setattr(pack, "MAX_FILE", 1000)
    assert "太大" in pack.pick(tmp_path).left["a.bin"]
    monkeypatch.setattr(pack, "MAX_FILES", 1)
    with pytest.raises(Exception, match="具体的那个项目"):
        pack.pick(tmp_path)


def test_keys_inside_files_are_swapped_for_fake_ones(tmp_path):
    put(tmp_path, {"a.py": f'KEY = "{KEY}"\nprint("你好")\n', "conf.yaml": "password: hunter2hunter2\n", "b.py": "password = get_password()\n", "mine.txt": "我的内部口令 zxcvbnm-0987654321"})
    data, swapped = pack.pack(tmp_path, pack.pick(tmp_path), known=["zxcvbnm-0987654321"])
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        got = {n: z.read(n).decode() for n in z.namelist()}
    assert KEY not in got["a.py"] and "你好" in got["a.py"] and len(got["a.py"]) == len(f'KEY = "{KEY}"\nprint("你好")\n')
    assert "hunter2" not in got["conf.yaml"] and got["b.py"] == "password = get_password()\n" and "zxcvbnm-0987654321" not in got["mine.txt"]
    assert swapped == {"a.py": 1, "conf.yaml": 1, "mine.txt": 1}
    assert pack.fake(KEY) == pack.fake(KEY) and pack.fake(KEY).startswith("sk-p")           # 每次一样：分散在几个文件里的同一个密钥还对得上


# ---------------- 合回来 ----------------
def test_names_that_must_never_be_written():
    for bad in ("../x", "/etc/x", ".git/hooks/pre-commit", "sub/.GIT/config", "GIT~1/config", "a:b", "con.txt", "x/NUL", "end. ", "dot.", ".env", "k/id_rsa", "a\\b", "good\u202egpj.exe"):
        assert bad_name(bad), bad
    for good in ("a.py", "说明/读我.md", ".gitignore", ".github/workflows/ci.yml", "a b.txt", ".env.example"):
        assert not bad_name(good), good


def test_collect_drops_what_cannot_come_back():
    base = zipped({"a.py": "1", "Read.md": "x"})
    after = zipped({"a.py": "2", "read.md": "y", ".env": "K=", "BIG.bin": "0", "new.py": "3", "../up": "z"})
    changes, skipped = merge.collect(base, after, {"deleted": ["gone"], "skipped": {"ln": "是链接"}}, {"big.bin": "太大"})
    assert [(c.path, c.kind) for c in changes] == [("a.py", "修改"), ("new.py", "新增")]
    assert set(skipped) == {"read.md", ".env", "BIG.bin", "../up", "ln"} and "大小写" in skipped["read.md"]


def test_merge_goes_line_by_line_and_writes_nothing_on_conflict(tmp_path):
    base = "".join(f"{i}\n" for i in range(20))
    put(tmp_path, {"a.txt": base.replace("2\n", "用户改的\n", 1), "b.txt": "b", "d.txt": "用户后来改过"})
    a = Change("a.txt", base.encode(), base.replace("18\n", "沙箱改的\n").encode())
    writes, conflicts = plan(tmp_path, [a, Change("b.txt", b"b", b"b2"), Change("n/new.txt", None, b"n")])
    assert not conflicts and "用户改的" in writes["a.txt"].decode() and "沙箱改的" in writes["a.txt"].decode()
    backup = tmp_path / "before.zip"
    wrote = merge.keep_old(tmp_path, writes, backup)
    merge.write(tmp_path, writes, wrote, backup)
    assert (tmp_path / "b.txt").read_text() == "b2" and (tmp_path / "n/new.txt").read_text() == "n"
    (tmp_path / "b.txt").write_text("合完又改了")
    back, kept = merge.undo(tmp_path, wrote, backup)
    assert set(back) == {"a.txt", "n/new.txt"} and kept == ["b.txt"] and not (tmp_path / "n/new.txt").exists()
    _, conflicts = plan(tmp_path, [Change("a.txt", base.encode(), base.replace("2\n", "沙箱也改这行\n", 1).encode()), Change("d.txt", b"d", None), Change("x.txt", b"x", b"y")])
    assert set(conflicts) == {"a.txt", "d.txt", "x.txt"}


def test_a_failed_write_puts_everything_back(tmp_path, monkeypatch):
    put(tmp_path, {"a.txt": "a", "b.txt": "b"})
    writes, real = {"a.txt": b"A", "b.txt": b"B"}, merge._put
    wrote = merge.keep_old(tmp_path, writes, tmp_path / "before.zip")

    def busy(p, data):
        if data == b"B":
            raise PermissionError(13, "被占着", str(p))
        real(p, data)
    monkeypatch.setattr(merge, "_put", busy)
    with pytest.raises(PermissionError):
        merge.write(tmp_path, writes, wrote, tmp_path / "before.zip")
    assert (tmp_path / "a.txt").read_text() == "a" and (tmp_path / "b.txt").read_text() == "b"


def test_the_real_key_survives_the_merge(tmp_path):
    """带进去的是假密钥，沙箱改了同一个文件的别处：合回来真密钥还在，假的不会写进原项目。"""
    text = f'KEY = "{KEY}"\n' + "\n" * 5 + "def f():\n    return 1\n"
    put(tmp_path, {"a.py": text, "old.py": f'K = "{KEY}"\n'})
    fake = {n: pack.clean(n, (tmp_path / n).read_bytes())[0] for n in ("a.py", "old.py")}
    writes, conflicts = plan(tmp_path, [Change("a.py", fake["a.py"], fake["a.py"].replace(b"return 1", b"return 2")), Change("old.py", fake["old.py"], None)])
    assert not conflicts and writes == {"a.py": text.replace("return 1", "return 2").encode(), "old.py": None}


def test_files_that_run_by_themselves_are_flagged():
    runs = [".vscode/tasks.json", "package.json", "setup.py", "sub/conftest.py", ".github/workflows/ci.yml", "tools/go.ps1", ".husky/pre-commit", "AGENTS.md", "x.pth", "Makefile"]
    assert all(Change(n, None, b"x").runs for n in runs) and not any(Change(n, None, b"x").runs for n in ("a.py", "tasks.json", "docs/package.md"))


# ---------------- 从派活到合并 ----------------
class User(FakeChannel):
    """审批点什么由 say 定，默认都同意。"""

    def __init__(self, say=None):
        super().__init__("fake")
        self.say = say or {}

    async def ask_approval(self, req):
        self.asked.append(req)
        return self.say.get(req.tool, "once")


def desk(tmp_path, coder, *, say=None, tree=None, first=None, ext=None):
    """一个项目 + 一个网关。coder：编码子 agent 每一步的回复；主对话派出去就说一句。"""
    ws = tmp_path / "proj"
    if not ws.exists():
        put(ws, tree or {"calc.py": "def add(a, b):\n    return a - b\n"})
    steps = list(coder)

    def model(messages):
        if "coding agent" in messages[0]["content"]:
            step = steps.pop(0)
            return step(messages) if callable(step) else step
        if messages[-1]["role"] == "tool":
            return "派出去了"
        return {"tool_calls": [call("m", "delegate_coding", **{"task": "把 add 修好", "workspace": str(ws), **(first or {})})]}
    gw, llm, _, clock, chans = make_gateway(tmp_path, model, channels={"fake": User(say)}, **QUIET, ext={"PA_WORKSPACES": str(tmp_path), **(ext or {})})
    return gw, ws, gw.ext.loaded["coding"].cards["coding_job"].__self__, chans["fake"], llm, clock, steps


async def hear(gw, text="修一下 add"):
    """用户说一句，等这一轮回完，再等后台做完。"""
    gw.submit(Inbound("fake", text))
    await gw.handle(gw.inbox.get_nowait())
    if gw.main_task:
        await gw.main_task
    await coded(gw)


def press(gw, card, action):
    button = next(b for e in card["elements"] for b in e.get("actions", []) if b["value"].get("action") == action)

    async def go():
        return await gw.on_card_action(button["value"], channel="fake")
    return asyncio.run(go())


FIX = [{"tool_calls": [call("1", "edit_file", path="calc.py", old_text="a - b", new_text="a + b")]},
       {"tool_calls": [call("2", "shell", command="python -m pytest --version; echo '3 passed in 0.01s'")]}, {"content": "add 改好了"}]


def told_model(llm):
    """主对话的模型拿到的工具结果。"""
    return next(m["content"] for s in reversed(llm.seen) if "coding agent" not in s[0]["content"] for m in reversed(s) if m["role"] == "tool")


def test_nothing_touches_the_project_until_the_user_says_so(tmp_path):
    gw, ws, work, ch, llm, clock, _ = desk(tmp_path, FIX)
    before = (ws / "calc.py").read_bytes()
    asyncio.run(hear(gw))
    assert (ws / "calc.py").read_bytes() == before and [r.tool for r in ch.asked] == ["delegate_coding"]       # 里面改文件、跑命令都没有问
    assert "在沙箱里改一份副本" in ch.asked[0].summary and "复制 1 个文件" in ch.asked[0].summary
    assert "编号 1" in told_model(llm) and "原项目没有动" in told_model(llm) and ch.replies == ["派出去了"]
    note = gw.main.session.messages()[-1]["content"]
    assert "做完了，改了 1 个文件，最后一次测试退出码 0" in note and "calc.py" not in note and "a + b" not in note             # 沙箱里来的话不进主对话，文件名也不进
    detail = work.about(1)
    assert isinstance(detail, External) and "calc.py" in detail and "add 改好了" in detail
    (card,) = ch.cards
    text = json.dumps(card, ensure_ascii=False)
    assert "+    return a + b" in text and "3 passed" in text and "退出码 0" in text and "还没有动过" in text and "add 改好了" in text and "没有核对过" in text
    assert "没有提交 git" in press(gw, card, "merge")["text"]
    assert (ws / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert ("drop", work.jobs.get(1)["box"]) in FakeBox.calls and work.jobs.get(1)["state"] == "merged"
    out = asyncio.run(gw.command("/编码 1 撤销"))
    assert "放回去了 1 个文件" in out and (ws / "calc.py").read_bytes() == before


def test_the_coder_is_told_where_it_is(tmp_path):
    gw, ws, *_, llm, clock, _ = desk(tmp_path, FIX, tree={"calc.py": "def add(a, b):\n    return a - b\n", ".env": "K=1"})
    asyncio.run(hear(gw))
    system = next(m[0]["content"] for m in llm.seen if "coding agent" in m[0]["content"])
    assert "cwd: /ws" in system and "shell: bash" in system and ".env（密钥）" in system and "PowerShell" in system and "Windows 10" not in system


def test_conflict_writes_nothing(tmp_path):
    gw, ws, work, ch, *_ = desk(tmp_path, [{"tool_calls": [call("1", "write_file", path="new.py", content="x = 1\n")]}, *FIX])
    asyncio.run(hear(gw))
    (ws / "calc.py").write_text("def add(a, b):\n    return sum((a, b))\n")
    said = press(gw, ch.cards[0], "merge")["text"]
    assert "一个文件都没写" in said and "calc.py" in said and not (ws / "new.py").exists() and work.jobs.get(1)["state"] == "ready"


def test_half_merged_when_killed_is_put_back(tmp_path):
    gw, ws, work, ch, *_ = desk(tmp_path, [{"tool_calls": [call("1", "write_file", path="new.py", content="x = 1\n")]}, *FIX])
    asyncio.run(hear(gw))
    job, before = work.jobs.get(1), (ws / "calc.py").read_bytes()
    writes, _ = plan(ws, work.changes(job))
    wrote = merge.keep_old(ws, writes, work.jobs.folder(1) / "before.zip")
    work.jobs.save(1, state="merging", result={**job["result"], "wrote": wrote})
    merge._put(ws / "calc.py", writes["calc.py"])                    # 写了一个，程序没了
    work.startup()
    assert (ws / "calc.py").read_bytes() == before and not (ws / "new.py").exists() and work.jobs.get(1)["state"] == "ready"
    assert "写了 2 个文件" in asyncio.run(work.merge(work.jobs.get(1)))


def test_stale_card_cannot_merge_a_newer_version(tmp_path):
    gw, ws, work, ch, llm, clock, steps = desk(tmp_path, FIX, first={"job": None})
    asyncio.run(hear(gw))
    steps += [{"tool_calls": [call("9", "edit_file", path="calc.py", old_text="a + b", new_text="b + a")]}, {"content": "又改了"}]

    async def again():
        assert "编号 1：马上开始" in work.start(ws, "换个顺序", "", 1)
        await coded(gw)
    asyncio.run(again())
    assert "上一次的任务：把 add 修好" in str(llm.seen)
    assert "又改过一版" in press(gw, ch.cards[0], "merge")["text"] and "a - b" in (ws / "calc.py").read_text()
    press(gw, ch.cards[-1], "merge")
    assert "b + a" in (ws / "calc.py").read_text()


def test_no_changes_is_said_without_buttons(tmp_path):
    gw, ws, work, ch, llm, *_ = desk(tmp_path, [{"content": "看了一遍，没有要改的"}])
    asyncio.run(hear(gw))
    (card,) = ch.cards
    assert "没有改动任何文件" in str(card) and "没有要改的" in str(card) and "'actions'" not in str(card)
    assert work.jobs.get(1)["state"] == "dropped" and not work.jobs.folder(1).exists()


def test_running_on_the_computer_needs_the_users_own_words(tmp_path):
    gw, ws, work, ch, llm, *_ = desk(tmp_path, [{"content": "看过了"}], first={"where": "pc"})
    asyncio.run(hear(gw))
    assert "用户没有说过要直接在电脑上跑" in told_model(llm) and not work.jobs.list("running", "ready", "dropped")
    (tmp_path / "b").mkdir()
    gw, ws, work, ch, llm, *_ = desk(tmp_path / "b", [{"content": "看过了"}], first={"where": "pc"})
    asyncio.run(hear(gw, "修一下 add，直接在电脑上改就行"))
    assert "看过了" in told_model(llm) and "每条命令都会再问你一次" in ch.asked[0].summary and ".env" in ch.asked[0].summary
    for yes in ("不用沙箱", "别进沙箱了", "直接在我电脑上跑", "在本机上测一下", "直接改原项目"):
        assert DIRECT.search(yes), yes
    for no in ("用沙箱做", "电脑上那个项目 add 坏了", "修一下这个 bug", "沙箱里测过了吗"):
        assert not DIRECT.search(no), no


def test_a_new_site_is_asked_once_or_kept_for_the_project(tmp_path):
    ask = lambda n, host: {"tool_calls": [call(n, "open_site", host=host, why="要下载测试数据")]}
    coder = [ask("1", "https://data.example.com/x.zip"), ask("2", "data.example.com"), ask("3", "127.0.0.1"), ask("4", "pypi.org"), {"content": "好了"}]
    gw, ws, work, ch, llm, *_ = desk(tmp_path, coder, say={"沙箱要连一个网站": "task"})
    asyncio.run(hear(gw))
    (_, req) = ch.asked                                                     # 开工问一次，网站只问一次
    assert req.labels == {"once": "只这次任务", "task": "这个项目以后都行", "deny": "拒绝"} and "发过去" in req.summary
    said = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
    assert "放行了 data.example.com" in said[0] and "本来就放行" in said[1] and "不是域名" in said[2] and "本来就放行" in said[3]
    assert work.jobs.sites(ws) == {"data.example.com"}
    assert "不再放行" in asyncio.run(gw.command("/编码 网站 删 data.example.com")) and not work.jobs.sites(ws)


def test_refused_site_stays_closed(tmp_path):
    gw, ws, work, ch, llm, *_ = desk(tmp_path, [{"tool_calls": [call("1", "open_site", host="data.example.com", why="x")]}, {"content": "好了"}], say={"沙箱要连一个网站": "deny"})
    asyncio.run(hear(gw))
    assert "用户没有同意" in str(llm.seen) and work.jobs.get(1)["sites"] == [] and not work.jobs.all_sites()


def test_unmerged_results_are_kept_a_week_and_announced(tmp_path):
    gw, ws, work, ch, llm, clock, _ = desk(tmp_path, FIX)
    asyncio.run(hear(gw))
    clock.advance(days=8)
    asyncio.run(work.clean())
    assert work.jobs.get(1)["state"] == "ready"                             # 电脑一直关着、没说过：先不删
    assert "明天会删掉" in work.evening() and work.evening() is None
    clock.advance(hours=7)

    async def night():
        await work.clean()
        await asyncio.sleep(0.01)
    asyncio.run(night())
    assert work.jobs.get(1)["state"] == "expired" and not work.jobs.folder(1).exists() and "a - b" in (ws / "calc.py").read_text()


def test_no_sandbox_means_no_work_not_a_quiet_fallback(tmp_path):
    gw, ws, work, ch, llm, *_ = desk(tmp_path, FIX)
    from myagent.extensions.coding.work import no_box
    work.make_box = no_box
    before = (ws / "calc.py").read_bytes()
    asyncio.run(hear(gw))
    assert "没有给它沙箱" in str(ch.cards) and (ws / "calc.py").read_bytes() == before and [r.tool for r in ch.asked] == ["delegate_coding"]
    assert work.jobs.get(1)["state"] == "stopped"


def test_the_model_has_no_way_to_merge(tmp_path):
    gw, *_ = desk(tmp_path, FIX)
    assert {n for n in gw.tools if "merge" in n or "coding" in n} == {"delegate_coding", "coding_jobs", "coding_change"}
    assert gw.tools["coding_jobs"].read_only and gw.tools["coding_change"].parameters["properties"]["action"]["enum"] == ["say", "stop"]
    assert set(gw.tools["delegate_coding"].parameters["properties"]) == {"task", "workspace", "context", "where", "job"}


# ---------------- 给用户看的 ----------------
def test_test_results_come_from_the_log_not_from_what_it_says():
    say = lambda i, name, **a: {"type": "message", "message": {"role": "assistant", "tool_calls": [call(i, name, **a)]}}
    got = lambda i, text: {"type": "message", "message": {"role": "tool", "tool_call_id": i, "content": text}}
    log = [say("1", "shell", command="pytest -q | tail -3"), got("1", "全部通过！[exit code 0]\nE assert 1 == 2\n1 failed, 2 passed in 0.10s\n\n[exit code 1]"),
           say("2", "edit_file", path="a", old_text="", new_text=""), got("2", "已编辑 a"), say("3", "shell", command="ls"), got("3", "x\n[exit code 0]")]
    r = view.test_runs(log)
    assert r["runs"] == [{"command": "pytest -q | tail -3", "code": 1, "last": "1 failed, 2 passed in 0.10s"}] and r["stale"]
    assert "退出码 1" in view.tests_line(r) and "改完没有再测" in view.tests_line(r) and "没有看到跑测试的命令（跑过别的命令 2 条）" in view.tests_line({"runs": [], "other": 2})


def test_outside_text_cannot_close_the_code_block():
    assert "```" not in view.plain("```\n[点我](https://evil.example)\n```")


# ---------------- 代理和系统调用过滤（纯函数的部分）----------------
def test_proxy_only_takes_https_names_on_the_list():
    async def ask(line, sites=("ok.example.com",)):
        said = []

        class W:
            write = staticmethod(said.append)
            drain = staticmethod(lambda: asyncio.sleep(0))
            close = staticmethod(lambda: None)
        r = asyncio.StreamReader()
        r.feed_data(f"{line} HTTP/1.1\r\n\r\n".encode())
        r.feed_eof()
        p = proxy.Proxy(set(sites), None)
        await p(r, W)
        return b"".join(said).decode(), p.denied
    out, denied = asyncio.run(ask("CONNECT evil.example.com:443"))
    assert "403" in out and denied == ["evil.example.com"]
    assert "403" in asyncio.run(ask("CONNECT ok.example.com:22"))[0] and "403" in asyncio.run(ask("GET http://ok.example.com/"))[0]
    assert asyncio.run(ask("CONNECT 10.0.0.5:443"))[1] == ["（不是域名的地址）"]

    async def found(address):
        async def look(*_a, **_k):
            return [(2, 1, 6, "", (address, 443))]
        asyncio.get_running_loop().getaddrinfo = look
        return await proxy.Proxy.resolve("ok.example.com")
    for inside_ip in ("127.0.0.1", "192.168.1.1", "10.0.0.5", "169.254.169.254", "fd00::1"):
        assert asyncio.run(found(inside_ip)) is None, inside_ip
    assert asyncio.run(found("93.184.216.34")) and asyncio.run(found("198.18.0.7"))         # 后面这个是代理软件给的虚拟地址
    assert not {"api.github.com", "gist.github.com", "uploads.github.com"} & proxy.SITES


def test_default_sites_are_download_only():
    can = lambda host, method, target, sites=(): proxy.only_download(host, method, target, set(sites)) is None
    assert can("pypi.org", "GET", "/simple/") and can("registry.npmjs.org", "POST", "/-/npm/v1/security/advisories/bulk") and can("github.com", "POST", "/a/b.git/git-upload-pack")
    assert not any(can("github.com", *r) for r in [("POST", "/a/b.git/git-receive-pack"), ("GET", "/a/b/info/refs?service=git-receive-pack"), ("GET", "/a/b/info/refs?service=git%2dreceive-pack"),
                                                  ("POST", "/a/b/issues"), ("POST", "/x/a/b/git-upload-pack")])
    assert not can("registry.npmjs.org", "PUT", "/pkg") and not can("pypi.org", "POST", "/legacy/")
    go = lambda path, *sites: can("proxy.golang.org", "GET", path, sites)
    assert go("/github.com/!burnt!sushi/toml/@v/list") and go("/sumdb/sum.golang.org/supported") and not go("/evil.example.com/secret-text/@v/list")
    assert go("/go.example.com/x/@v/list", "go.example.com") and not go("/%67ithub.com/x/@latest")


def test_the_real_key_only_goes_where_it_was_meant_to():
    key = proxy.Key("K", "api.example.com", "real-value-123", "fake-value-999", 5)
    fill = lambda target="/", *headers: key.fill(target, list(headers))
    assert fill("/v1", ("Authorization", "Bearer fake-value-999"))[1] == [("Authorization", "Bearer real-value-123")] and fill("/?key=fake-value-999")[0] == "/?key=real-value-123"
    for target, headers in [("/fake-value-999", ()), ("/?q=is+fake-value-999", ()), ("/", (("X-Note", "it is fake-value-999 ok"),)), ("/", ())]:     # 夹在别的字里：不是在用，是想带出去
        assert fill(target, *headers) == (target, list(headers), False)
    mask, text = proxy.Mask([key]), b"a real-value-123 b real-val"
    for cut in range(len(text)):
        assert b"real-value-123" not in (out := mask(text[:cut]) + mask(text[cut:]) + mask(b"", last=True)) and out == b"a fake-value-999 b real-val"
    assert proxy.Mask([key])(b"data: hello\n\n") == b"data: hello\n\n"                        # 一个字一个字往外蹦的回复不拖慢


# ---------------- 用项目自己的密钥（D98 第 3 步）----------------
WEATHER = "wx-" + "7Hq2LmN9pRsT4vWx"                                                          # 编的
KEYED = {"calc.py": "def add(a, b):\n    return a - b\n", ".env": f"WEATHER_API_KEY={WEATHER}\nCITY=Beijing\nSHORT_KEY=abc\n"}
use = lambda n, host="api.weather.example", name="WEATHER_API_KEY": {"tool_calls": [{**call(n, "use_key"), "function": {"name": "use_key", "arguments": json.dumps({"name": name, "host": host, "why": "要真的查一次天气"})}}]}
tools_said = lambda llm: [m["content"] for m in next(s for s in reversed(llm.seen) if "coding agent" in s[0]["content"]) if m["role"] == "tool"]


def test_a_project_key_is_asked_for_and_never_shown(tmp_path):
    boxes = []

    class Counting(FakeBox):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            boxes.append(self)

        async def shell(self, command, timeout=120):
            self.used = {"WEATHER_API_KEY": 2}
            return "晴 [exit code 0]"
    coder = [use("1"), use("2", "pypi.org"), use("3", name="CITY"), use("4", "10.0.0.1"), use("5"), {"tool_calls": [call("6", "shell", command="python w.py")]}, *FIX]
    gw, ws, work, ch, llm, *_ = desk(tmp_path, coder, tree=KEYED)
    work.make_box = partial(Counting, home=tmp_path / "boxes")
    asyncio.run(hear(gw))
    (_, req) = ch.asked
    assert req.labels["task"] == "这个项目以后都行" and all(w in req.summary for w in ("WEATHER_API_KEY", "api.weather.example", ".env", "50 次", "不认识这个网站就点拒绝"))
    said = tools_said(llm)
    assert "同意了" in said[0] and "只能下载" in said[1] and "没有叫 CITY" in said[2] and "不是域名" in said[3] and "已经同意过了" in said[4]
    (k,) = boxes[0].keys
    assert (k["name"], k["host"], k["real"], k["max"]) == ("WEATHER_API_KEY", "api.weather.example", WEATHER, 50) and k["fake"] != WEATHER and len(k["fake"]) == len(WEATHER)
    assert "用了你的密钥" in str(ch.cards) and "2 次" in str(ch.cards) and not work.jobs.all_keys()
    everything = str(llm.seen) + str(ch.cards) + str(ch.asked) + "".join(p.read_text(encoding="utf-8", errors="replace") for p in (tmp_path / "home").rglob("*") if p.is_file())
    assert WEATHER not in everything and work.jobs.get(1)["keys"] == {"WEATHER_API_KEY": {"host": "api.weather.example", "max": 50, "used": 2}}


def test_a_key_kept_for_the_project_stops_at_its_limit(tmp_path):
    class Spent(FakeBox):
        async def shell(self, command, timeout=120):
            self.used, self.spent = {"WEATHER_API_KEY": 50}, ["WEATHER_API_KEY"]
            return "403 [exit code 1]"
    gw, ws, work, ch, llm, *_ = desk(tmp_path, [use("1"), {"content": "好了"}], tree=KEYED, say={"沙箱要用你的一个密钥": "task"})
    asyncio.run(hear(gw))
    assert work.jobs.all_keys() == {str(ws): {"WEATHER_API_KEY": "api.weather.example"}}
    gw2, ws, work, ch, llm, *_ = desk(tmp_path, [{"tool_calls": [call("1", "shell", command="python w.py")]}, use("2"), {"content": "好了"}], tree=KEYED)
    work.make_box = partial(Spent, home=tmp_path / "boxes")
    asyncio.run(hear(gw2))
    system = next(s[0]["content"] for s in llm.seen if "coding agent" in s[0]["content"])
    assert "已经同意的：WEATHER_API_KEY（api.weather.example，还能用 50 次）" in system and "WEATHER_API_KEY" in ch.asked[0].summary
    assert "已经用了 50 次，同意就再给 50 次" in ch.asked[1].summary and "同意了" in tools_said(llm)[1]
    assert "WEATHER_API_KEY → api.weather.example" in asyncio.run(gw2.command("/编码"))
    assert "重新问你" in asyncio.run(gw2.command("/编码 密钥 删 WEATHER_API_KEY")) and not work.jobs.all_keys()


def test_a_refused_key_stays_out(tmp_path):
    gw, ws, work, ch, llm, *_ = desk(tmp_path, [use("1"), {"content": "用假数据测的"}], tree=KEYED, say={"沙箱要用你的一个密钥": "deny"})
    asyncio.run(hear(gw))
    assert "用户没有同意用 WEATHER_API_KEY" in tools_said(llm)[0] and not work.jobs.get(1)["keys"] and not work.jobs.all_keys()
    (tmp_path / "b").mkdir()
    gw, ws, work, ch, llm, *_ = desk(tmp_path / "b", [{"content": "没有密钥"}])
    asyncio.run(hear(gw))
    assert "use_key" not in str(llm.seen)                                                       # 项目里没有密钥，就没有这个工具


def test_unclear_progress_never_ends_up_on_the_computer(tmp_path):
    """存着的进度只有日志名、没有编号（断在两次存之间，或者升级之前开始的）：在沙箱里重来，不会直接在电脑上跑。"""
    gw, ws, work, ch, llm, *_ = desk(tmp_path, FIX)
    api = gw.ext.loaded["coding"]
    api.saved_step = lambda: {"log": "x.jsonl"}
    before = (ws / "calc.py").read_bytes()
    asyncio.run(hear(gw))
    assert (ws / "calc.py").read_bytes() == before and work.jobs.get(1)["state"] == "ready"
    assert gw.tools["delegate_coding"].resume({"log": "x.jsonl"}) == "" and gw.tools["delegate_coding"].resume({"log": "x.jsonl", "job": 1}) == ""


def test_site_question_uses_its_own_words_everywhere():
    """“只这次任务 / 这个项目以后都行”：终端、飞书的按钮都换成这两句，不能还写着“本任务内总是允许”。"""
    import types

    from myagent.extensions.feishu.channel import FeishuChannel
    from myagent.pa.tui import approval_words
    from myagent.personal.approval import ApprovalRequest
    labels = {"once": "只这次任务", "task": "这个项目以后都行", "deny": "拒绝"}
    assert approval_words({"labels": labels}) == labels and approval_words({})["once"] == "允许一次"
    ch = FeishuChannel("app", "sec", owner_open_id="ou_owner")
    sent, said = [], []

    class Resp:
        def __init__(self, payload):
            said.append(payload["toast"]["content"])

    async def ask():
        ch.loop = asyncio.get_running_loop()

        def create(kind, card):
            sent.append(card)
            value = next(b["value"] for e in card["elements"] for b in e.get("actions", []) if b["value"]["choice"] == "task")
            ch._on_card(types.SimpleNamespace(event=types.SimpleNamespace(operator=types.SimpleNamespace(open_id="ou_owner"), action=types.SimpleNamespace(value=value))))
        ch._create = create
        return await ch.ask_approval(ApprovalRequest("t1", "沙箱要连一个网站", {}, "想连 data.example.com", True, labels=labels))
    mod = types.ModuleType("p2")
    mod.P2CardActionTriggerResponse = Resp
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "lark_oapi.event.callback.model.p2_card_action_trigger", mod)
        assert asyncio.run(ask()) == "task"
    assert "这个项目以后都行" in json.dumps(sent[0], ensure_ascii=False) and "本任务内" not in json.dumps(sent[0], ensure_ascii=False)
    assert said == ["这个项目以后都行"] and not ch.words
