"""修 bug 的评测自己有没有算错（D98 第 4 步）：放行哪些命令、什么算“没修好”、什么不算。不碰沙箱，不调模型。"""
import asyncio

import pytest

from eval import bugfix
from helpers import call
from myagent.llm import FakeLLM

CASE = bugfix.CASES[0]


class Judge:
    async def grade(self, id_, case, ws):
        return all(new in (ws / p).read_text(encoding="utf-8") for p, _, new in case.fix), "看过了"


def solve(tmp_path, monkeypatch, coder, budget=lambda n=0: None):
    monkeypatch.setattr(bugfix, "OUT", tmp_path / "out")
    return asyncio.run(bugfix.solve(CASE, "pc", coder, Judge(), budget, tmp_path))


def test_which_commands_run_without_asking():
    for good in ("python -m pytest -q", "cd a; python show.py b.json", "python main.py 2>&1 | Select-Object -Last 20", "pip install -r requirements.txt",
                 "Get-ChildItem -Recurse -File bills, tests | Select-Object FullName, Length | Format-Table -AutoSize",
                 "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; python main.py", "@'\nprint(1)\n'@ | python -", "$j = Start-Job { python main.py }; Wait-Job $j -Timeout 9; Receive-Job $j; Remove-Job $j -Force",
                 "python x.py; $LASTEXITCODE", "if (Test-Path a.py) { type a.py } else { dir }", "cd C:\\t\\proj; dir",
                 '$env:PYTHONUTF8=1; python notes.py md 目录', 'python -c "x = 2 > 1; print(x)"', "python a.py 2>$null", "git diff"):
        assert bugfix.allowed(good, bugfix.Path("C:/t/proj")), good
    for bad in ("Remove-Item x -Recurse", "python a.py > out.txt", "python a.py; rm -r .", "& { Stop-Process 1 }", "git push", "Set-Content a.py 1",
                "curl http://x", "type C:\\Users\\u\\a.txt", "cat ~/.ssh/id_rsa", r"dir \\nas\a", r"type '\\nas\a'", "dir $env:USERPROFILE", "cd ../..; dir", 'python -c "open(r\'D:\\\\x\')"', "echo ([IO.File]::Delete('a'))",
                "Start-Job { rm a.py }", "Start-Process notepad", "format c", "notepad a.py", "$x = Remove-Item a", "copy-item a b", "git commit -m x", "python a.py && shutdown /s", "python a.py\nInvoke-Expression x"):
        assert not bugfix.allowed(bad, bugfix.Path("C:/t/proj")), bad


def test_fixed_and_not_fixed(tmp_path, monkeypatch):
    row = solve(tmp_path / "a", monkeypatch, bugfix.scripted(CASE))
    assert row["passed"] and row["why"] == "" and row["denied"] == [] and row["calls"] == len(CASE.fix) + 3
    row = solve(tmp_path / "b", monkeypatch, FakeLLM([{"tool_calls": [call("x", "shell", command="git push")]}, "修好了"]))
    assert not row["passed"] and row["denied"] == ["git push"]


def test_a_broken_model_service_is_not_a_failed_fix(tmp_path, monkeypatch):
    class Down(FakeLLM):
        async def stream(self, *a, **kw):
            raise ConnectionError("连不上")
    with pytest.raises(ConnectionError):
        solve(tmp_path, monkeypatch, Down([]))


def test_running_out(tmp_path, monkeypatch):
    def out(everything):
        def budget(n=0):
            raise bugfix.Enough("到了上限", everything)
        return budget
    row = solve(tmp_path / "a", monkeypatch, bugfix.scripted(CASE), out(False))         # 这一题用完了：算没修好，写明原因
    assert not row["passed"] and row["why"] == "到了上限"
    with pytest.raises(bugfix.Enough):                                                  # 总的用完了：这题不算
        solve(tmp_path / "b", monkeypatch, bugfix.scripted(CASE), out(True))


def test_report_leaves_errors_out(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bugfix, "OUT", tmp_path)
    row = {"case": CASE.name, "arm": "box", "passed": True, "calls": 4, "given": 1000, "got": 50, "seconds": 9, "asked": 1, "denied": [], "why": ""}
    rows = [{"case": CASE.name, "arm": "box", "error": "断网", "given": 5}, row, {**row, "arm": "pc", "passed": False, "why": "到了上限"},
            {"case": bugfix.CASES[1].name, "arm": "pc", "error": "断网", "given": 5}]
    (tmp_path / "live.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    text = bugfix.report()
    assert "沙箱：做了 1 道，修好 1 道" in text and "直接在电脑上：做了 1 道，修好 0 道" in text and "（直接在电脑上）到了上限" in text
    assert text.count("断网") == 1                        # 后来做成了的那次，前面的出错不再提
