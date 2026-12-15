"""D41：轻量任务账本。TTL 到期不删，只在晚间消息里问“继续 / 改期 / 关闭”；task_view 统一四类来源。"""
import asyncio
from datetime import datetime

import pytest

from helpers import make_gateway
from myagent.personal.tasks import create_task, expired_tasks, get_task, task_view_counts

NOW = datetime(2026, 12, 7, 10, 0)


def test_ttl_expiry_is_asked_in_evening_not_deleted(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=NOW)
    t = create_task(memory.store, clock, kind="trip", goal="12-20 去上海参加会议", space="travel",
                    expires_at=clock.time() + 86400)
    assert t["id"].startswith("trip-20261207") and t["status"] == "draft"
    assert expired_tasks(memory.store, clock) == []
    clock.advance(days=2)
    assert [x["id"] for x in expired_tasks(memory.store, clock)] == [t["id"]]
    checkin = asyncio.run(gw.run_evening_checkin(deliver=False))
    assert "到期的任务" in checkin["text"] and f"/task keep {t['id']}" in checkin["text"]
    assert get_task(memory.store, t["id"])["status"] == "draft"          # 到期不删、不自动关
    assert "再问" in asyncio.run(gw.command(f"/task keep {t['id']}"))
    assert expired_tasks(memory.store, clock) == []
    asyncio.run(gw.command(f"/task snooze {t['id']} 0"))                 # 非法天数
    assert "天数" in asyncio.run(gw.command(f"/task snooze {t['id']} 0"))
    assert "done" in asyncio.run(gw.command(f"/task done {t['id']}"))
    assert "不需要续期" in asyncio.run(gw.command(f"/task keep {t['id']}"))
    assert "找不到" in asyncio.run(gw.command("/task close nope"))


def test_task_view_unifies_sources(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=NOW)
    store = memory.store
    create_task(store, clock, kind="trip", goal="去杭州", space="travel")
    item = store.upsert_item("arxiv", "2612.00001", "u", "论文", clock.time())
    store.record_feedback(item, "to_read")
    store.add_reminder("r1", "交作业", clock.time() + 3600, "mail")
    counts = task_view_counts(store)
    assert counts == {"task": {"open": 1}, "reading": {"open": 1}, "reminder": {"open": 1}}
    assert task_view_counts(store, "travel") == {"task": {"open": 1}}
    text = asyncio.run(gw.command("/task"))
    assert "去杭州" in text and "待读论文 1/0/0" in text


def test_goal_goes_through_write_filter(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, [], start=NOW)
    with pytest.raises(ValueError, match="拦截"):
        create_task(memory.store, clock, kind="trip", goal="出差带上 sk-abcdefghijklmnopqrstuvwxyz123456",
                    space="travel")
    with pytest.raises(ValueError):
        create_task(memory.store, clock, kind="todo", goal="x", space="travel")
