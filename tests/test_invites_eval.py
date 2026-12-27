"""D85 ⑫ 社交邀约评测的离线检查：用例全过，代码或模型出错时抓得出来。"""
import asyncio
import json

from eval.invites import load_cases, report, run_case, run_cases
from myagent.extensions.invites import compare


def by(id_):
    return next(c for c in load_cases() if c["id"] == id_)


def test_every_case_passes_offline(tmp_path):
    cases = load_cases()
    rows = asyncio.run(run_cases(cases, tmp_path))
    assert len(rows) == 22 and not [r for r in rows if "error" in r or r["bad"] or r["leak"]], [r for r in rows if r.get("error") or r.get("bad")]
    assert not sum(r["missed"] + r["extra"] for r in rows) and all(r["asks"] <= r["limit"] for r in rows)
    text = report(rows, {"模型": "离线"})
    assert "全对：22 / 22" in text and "漏掉的冲突：0 处" in text and json.dumps(rows, ensure_ascii=False)


def test_mistakes_are_caught(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    lost = asyncio.run(run_case({**by("travel-time-counts"), "args": {"who": "小林", "when": "下周五", "city": "杭州"}}, tmp_path / "a"))
    assert any("假设应为 []" in b for b in lost["bad"])                                               # 模型漏抄了几点、多久
    ignored = asyncio.run(run_case({**by("day-unknown"), "args": {"who": "阿哲", "when": "", "city": "上海"}}, tmp_path / "b"))
    assert ignored["bad"] == []                                                                    # 没填和填了认不出的日子，结果都是去问
    monkeypatch.setattr(compare, "impacts", lambda p, f: [])
    blind = asyncio.run(run_case(by("clash-afternoon"), tmp_path / "c"))
    assert blind["missed"] == 1 and "冲突应为 ['event']，实际 []" in "；".join(blind["bad"])
    assert "漏掉的冲突：1 处" in report([blind], {})
